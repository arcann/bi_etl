import logging
import os
import tempfile
import weakref
from io import BytesIO, FileIO, RawIOBase, BufferedIOBase, BufferedReader
from typing import Optional, Union, BinaryIO, TextIO

from bi_etl.config import notifiers_config


def _remove_temp_file(path: str):
    """
    Remove a temporary attachment file. Used as the finalizer of :class:`NotifierAttachment`.

    Parameters
    ----------
    path:
        The file to remove.
    """
    try:
        os.unlink(path)
    except FileNotFoundError:
        pass
    except OSError as e:
        # For example, Windows can't remove a file that is still open
        logging.getLogger(__name__).warning(f"Could not remove temporary attachment file {path}: {e!r}")


class _AttachmentFileReader(BufferedReader):
    """
    Reader for the temporary file of a :class:`NotifierAttachment`.

    It keeps a reference to the attachment so that the temporary file is not removed while it is being read.
    """

    def __init__(self, attachment: 'NotifierAttachment', path: str):
        """
        Open the temporary file.

        Parameters
        ----------
        attachment:
            The attachment that owns the file.
        path:
            Path of the temporary file.
        """
        super().__init__(FileIO(path, 'rb'))
        self._attachment = attachment


class NotifierAttachment:
    """
    An attachment for a notification.

    The content is copied when the attachment is created, so the file (or other object) that it was created from
    can be closed or changed afterwards. Content from a file like object that is larger than
    ``spill_to_disk_bytes`` is kept in a temporary file instead of in memory.
    The temporary file is removed when the attachment is garbage collected or the program exits.
    """

    #: Content of file like objects that is larger than this many bytes is kept in a temporary file.
    spill_to_disk_bytes: int = 16 * 1024 * 1024

    _chunk_size = 1024 * 1024

    def __init__(
        self,
        content: Union[RawIOBase, BinaryIO, TextIO, bytes, str] = None,
        *,
        filename: Optional[str] = None,
        spill_to_disk_bytes: Optional[int] = None,
    ):
        """
        Create the attachment and copy its content.

        Parameters
        ----------
        content:
            Content of the attachment. File like objects are read from the start to the end.
            Text content is stored as utf-8.
        filename:
            Optional only if content is a FileIO type object that has name.
            Note: If this name is provided, it overrides content.name value if that also exists.
        spill_to_disk_bytes:
            Overrides the class attribute of the same name.
            Only applies to file like objects, since bytes and str content is already in memory.

        Raises
        ------
        ValueError
            If there is no filename, or ``content.read()`` returns something other than str or bytes.
        """
        if spill_to_disk_bytes is not None:
            self.spill_to_disk_bytes = spill_to_disk_bytes
        self._data: Optional[bytes] = None
        self._temp_path: Optional[str] = None
        self._finalizer: Optional[weakref.finalize] = None

        if hasattr(content, 'read'):
            try:
                # noinspection PyUnresolvedReferences
                self.filename = content.name
            except AttributeError:
                self.filename = None

            if filename is not None:
                self.filename = filename
            if self.filename is None:
                raise ValueError("filename must be specified in either content.name or filename parameter")
            if hasattr(content, 'seek'):
                content.seek(0)
            self._copy_stream(content)
        else:
            if filename is None:
                raise ValueError("filename must be specified if content is not a BufferedReader")
            self.filename = filename
            if isinstance(content, bytes):
                self._data = content
            else:
                self._data = str(content).encode("utf-8")

    def _open_temp_file(self) -> BinaryIO:
        """
        Create the temporary file and arrange for it to be removed.

        Returns
        -------
        BinaryIO
            The new file, open for writing.
        """
        fd, self._temp_path = tempfile.mkstemp(prefix='bi_etl_attachment_', suffix='.tmp')
        self._finalizer = weakref.finalize(self, _remove_temp_file, self._temp_path)
        return os.fdopen(fd, 'wb')

    def _copy_stream(self, stream):
        """
        Copy the content of a file like object into memory, or into a temporary file if it is large.

        Parameters
        ----------
        stream:
            The file like object, positioned at the start.

        Raises
        ------
        ValueError
            If ``stream.read()`` returns something other than str or bytes.
        """
        buffer = bytearray()
        temp_file = None
        try:
            while True:
                chunk = stream.read(self._chunk_size)
                if isinstance(chunk, str):
                    chunk = chunk.encode("utf-8")
                elif not isinstance(chunk, (bytes, bytearray)):
                    raise ValueError("content from content.read() was not str or bytes")
                if len(chunk) == 0:
                    break
                if temp_file is None:
                    buffer += chunk
                    if len(buffer) > self.spill_to_disk_bytes:
                        temp_file = self._open_temp_file()
                        temp_file.write(buffer)
                        buffer = bytearray()
                else:
                    temp_file.write(chunk)
        except BaseException:
            if temp_file is not None:
                temp_file.close()
                self._finalizer()
                self._temp_path = None
            raise
        if temp_file is not None:
            temp_file.close()
        else:
            self._data = bytes(buffer)

    @property
    def binary_reader(self) -> BufferedIOBase:
        """
        A new reader of the content, positioned at the start.

        Every call returns an independent reader, so the attachment can be used any number of times,
        and closing a reader has no effect on the attachment.
        """
        if self._temp_path is None:
            return BytesIO(self._data)
        return _AttachmentFileReader(self, self._temp_path)

    @property
    def str_content(self) -> str:
        """The content as text (utf-8). This loads all of the content into memory."""
        return self.bytes_content.decode("utf-8")

    @property
    def bytes_content(self) -> bytes:
        """The content as bytes. This loads all of the content into memory."""
        if self._temp_path is None:
            return self._data
        with open(self._temp_path, 'rb') as temp_file:
            return temp_file.read()


class NotifierBase(object):
    def __init__(self, *, name: Optional[str] = None):
        class_name = f"{self.__class__.__module__}.{self.__class__.__name__}"
        self.log = logging.getLogger(class_name)
        self.name = name or class_name
        self.config_section = notifiers_config.NotifierConfigBase(notifier_class=class_name)

    def __str__(self) -> str:
        return f"{self.__class__.__name__}({self.config_section})"

    def warn_kwargs(self, **kwargs):
        if kwargs is not None:
            if len(kwargs) > 0:
                self.log.warning(f"Extra arguments not used by this notifier ({len(kwargs)})")
                for key, value in kwargs.items():
                    self.log.warning(f"  {key} = {value}")

    def send(
            self,
            subject: str,
            message: str,
            sensitive_message: str = None,
            attachment: Optional[NotifierAttachment] = None,
            throw_exception: bool = False,
            **kwargs
    ):
        pass

    def post_status(self, status_message):
        """
        Send a temporary status messages that gets overwritten with the next status message that is sent.

        Parameters
        ----------
        status_message

        Returns
        -------

        """
        raise NotImplementedError("This Notifier does not implement post_status")


class NotifierException(Exception):
    pass
