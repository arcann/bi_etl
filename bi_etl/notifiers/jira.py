import warnings
from datetime import datetime
from enum import Enum, auto
from typing import Optional, List, Dict, Any, Iterable

import bi_etl.config.notifiers_config as notifiers_config
from bi_etl.notifiers.notifier_base import NotifierBase, NotifierAttachment
from bi_etl.notifiers.notifier_retry import NotifierRetryMixin


class Jira(NotifierRetryMixin, NotifierBase):
    """
    Create (or update) Jira issues for notifications.

    Notifications that fail to be delivered are retried in the background
    (see :class:`~bi_etl.notifiers.notifier_retry.NotifierRetryMixin`)
    unless ``retry_enabled`` is False in the :class:`~bi_etl.config.notifiers_config.JiraNotifier` config section.
    """

    def __init__(self, config_section: notifiers_config.JiraNotifier, *, name: Optional[str] = None):
        super().__init__(name=name, retry_enabled=config_section.retry_enabled)
        self.config_section = config_section

        # On-instance import since jira is an optional requirement
        # noinspection PyUnresolvedReferences
        from jira.client import JIRA
        # noinspection PyUnresolvedReferences
        from jira.exceptions import JIRAError

        self.config_section = config_section
        options = dict()
        options['server'] = self.config_section.server
        user_id = self.config_section.user_id
        self.project = self.config_section.project
        password = self.config_section.get_password()
        self.log.debug(f"user id={user_id}")
        self.log.debug(f"server={options['server']}")
        self.log.debug(f'project={self.project}')

        try:
            self.jira_conn = JIRA(options, basic_auth=(user_id, password))
        except JIRAError as e:
            if 'CAPTCHA_CHALLENGE' in e.text:
                raise RuntimeError(f'Jira Login requests passing CAPTCHA CHALLENGE.  {e.text}')
            else:
                self.log.error(f'Error connecting to JIRA')
                self.log.exception(e)
                raise
        priority_name = self.config_section.priority
        if priority_name is not None:
            self.priority_id = self.get_priority_id(priority_name)
            self.log.debug(f'priority_name = {priority_name} priority_id={self.priority_id}')
        else:
            self.priority_id = None
            self.log.debug('priority not specified in config')

        self.subject_prefix = self.config_section.subject_prefix
        self.comment_on_each_instance = self.config_section.comment_on_each_instance
        self.component = self.config_section.component
        self.issue_type = self.config_section.issue_type
        exclude_statuses = self.config_section.exclude_statuses
        exclude_statuses_filter_list = []
        for status in exclude_statuses:
            exclude_statuses_filter_list.append(f'"{status}"')
        self.exclude_statuses_filter = ','.join(exclude_statuses_filter_list)

        self.auto_color_open_tag = f"{{color:#{self.config_section.auto_header_color}}}"
        self.auto_color_close_tag = "{color}"
        self.begin_auto_search_part = self.config_section.auto_header_begin_text
        self.begin_auto_line = ' '.join(
            [self.auto_color_open_tag, self.begin_auto_search_part, self.auto_color_close_tag]
        )
        self.end_auto_search_part = self.config_section.auto_header_end_text
        self.end_auto_line = ' '.join([self.auto_color_open_tag, self.end_auto_search_part, self.auto_color_close_tag])
        self._fields = None
        self._teams_map = None

    def get_priority_id(self, priority_name: str) -> str:
        priority_id = None
        for priority_object in self.jira_conn.priorities():
            if priority_object.name == priority_name:
                priority_id = priority_object.id
                break
        if priority_id is not None:
            return priority_id
        else:
            raise ValueError(f'Priority {priority_name} not found')

    def add_attachment(
            self,
            issue,
            attachment: NotifierAttachment,
    ):
        """
        Attach an attachment to an issue and returns a Resource for it.
        """
        if isinstance(attachment, tuple):
            warnings.warn(
                "tuple attachment (BufferedReader, filename) to Jira notifier is deprecated. "
                "Send NotifierAttachment instance instead."
            )
            io_reader, filename = attachment
            attachment = NotifierAttachment(io_reader, filename=filename)

        return self.jira_conn.add_attachment(
            issue=issue,
            attachment=attachment.binary_reader,
            filename=attachment.filename
        )

    def cleanup_attachments(
            self,
            issue,
            keep_first_attachment: bool,
            recent_attachments_to_keep: int,
    ):
        all_attachments = issue.fields.attachment
        user_attachments = []
        for attachment in all_attachments:
            if attachment.author.name == self.config_section.user_id:
                user_attachments.append(attachment)
        self.log.debug(f"Found {len(user_attachments)} user attachments")
        if len(user_attachments) > 0:
            self.log.debug(f"First user attachment = {user_attachments[0]}")
            self.log.debug(f"Last user attachment = {user_attachments[-1]}")
            keep_set = set()
            if keep_first_attachment:
                keep_set.add(user_attachments[0])
            if recent_attachments_to_keep > 0:
                keep_set.update(user_attachments[-1 * recent_attachments_to_keep:])
            for attachment in user_attachments:
                if attachment not in keep_set:
                    self.log.info(f"Deleting attachment {attachment}")
                    attachment.delete()

    def cleanup_comments(
            self,
            issue,
            keep_first_comment: bool,
            recent_comments_to_keep: int,
    ):
        all_comments = issue.fields.comment.comments
        user_comments = []
        for comment in all_comments:
            if comment.author.name == self.config_section.user_id:
                user_comments.append(comment)
        self.log.debug(f"Found {len(user_comments)} user comments")
        if len(user_comments) > 0:
            self.log.debug(f"First user comment = {user_comments[0].created}")
            self.log.debug(f"Last user comment = {user_comments[-1].created}")
            keep_set = set()
            # TODO: The first comment is not comments[0]. It is in the description text.
            #       However we need to not wipe out the human edits to that.
            #       Maybe add an HR ---- and/or h6. Smallest heading
            #       With a note that everything between that and the next marker will be
            #       removed by the bot.
            # issue.fields.description
            if keep_first_comment:
                keep_set.add(user_comments[0])
            if recent_comments_to_keep > 0:
                keep_set.update(user_comments[-1 * recent_comments_to_keep:])
            for comment in user_comments:
                if comment not in keep_set:
                    self.log.info(f"Deleting comment #{comment} from {comment.created}")
                    comment.delete()

    def update_description(
            self,
            issue,
            new_message_parts: List[str],
    ):
        class SearchStage(Enum):
            before_auto = auto()
            inside_auto = auto()
            after_auto = auto()

        description = issue.fields.description
        lines_before = list()
        auto_lines = list()
        lines_after = list()
        stage = SearchStage.before_auto
        previous_count = 1
        for num, line in enumerate(description.split('\n')):
            match stage:
                case SearchStage.before_auto:
                    if self.begin_auto_search_part in line:
                        stage = SearchStage.inside_auto
                        auto_lines.append(line)
                    else:
                        lines_before.append(line)
                case SearchStage.inside_auto:
                    if self.config_section.track_incident_count:
                        if self.config_section.incident_count_prefix in line:
                            prefix_pos = line.find(self.config_section.incident_count_prefix)
                            count_pos = prefix_pos + len(self.config_section.incident_count_prefix)
                            count_str = line[count_pos:]
                            try:
                                previous_count = int(count_str)
                            except ValueError:
                                previous_count = None
                    auto_lines.append(line)
                    if self.end_auto_search_part in line:
                        stage = SearchStage.after_auto
                case SearchStage.after_auto:
                    lines_after.append(line)

        if self.config_section.track_incident_count:
            # Update the new message with the incremented counter
            updated_new_message_parts = []
            for line in new_message_parts:
                if self.config_section.incident_count_prefix in line:
                    if previous_count is None:
                        count_str = 'Error'
                    else:
                        count_str = previous_count + 1
                    updated_new_message_parts.append(f"{self.config_section.incident_count_prefix}{count_str}")
                else:
                    updated_new_message_parts.append(line)
            new_message_parts = updated_new_message_parts

        # Build the new description with any manual text found + the new automated message
        new_description_lines = list()
        if len(lines_before) > 0:
            new_description_lines.extend(lines_before)
            new_description_lines.append("\n")
        new_description_lines.extend(new_message_parts)
        new_description_lines.extend(lines_after)

        new_description = '\n'.join(new_description_lines)

        self.log.debug(f"Updating {issue} description:\n{new_description}")
        issue.update(description=new_description)

    def search(
            self,
            subject: str,
            subject_alternates: Optional[Iterable[str]] = None,
    ):
        # Find already opened case, if there is one
        found_issues = set()
        almost_found_issues = set()
        search_subjects = [subject]
        if subject_alternates:
            search_subjects.extend(subject_alternates)
        for search_subject in search_subjects:
            # Remove any special characters that break JQL parsing
            # https://support.atlassian.com/jira-software-cloud/docs/search-syntax-for-text-fields/
            subject_escaped = search_subject
            reserved_list = [
                '\\', '+', '-', '[', ']', '(', ')', '{', '}',
                'AND', 'OR', 'NOT',
                '"', "'", '|', '&&', '!', '*', ':',
                '?', '~', '^', '%',
                '\t', '\n', '\r',
            ]
            for reserved in reserved_list:
                subject_escaped = subject_escaped.replace(reserved, ' ')

            issues = self.jira_conn.search_issues(
                f'project="{self.project}" '
                f'AND summary~"{subject_escaped}" '
                f'AND status not in ({self.exclude_statuses_filter})'
            )
            for iss in issues:
                # Double check that name matches since JIRA does a wildcard search and word stemming
                if iss.fields.summary.strip() == search_subject:
                    # self.log.debug('Potential match:')
                    # self.log.debug(p.fields.status)
                    # self.log.debug(p.fields.summary)
                    # self.log.debug(p.fields.description)
                    found_issues.add(iss)
                else:
                    almost_found_issues.add(iss)
        for issue in found_issues:
            if issue in almost_found_issues:
                almost_found_issues.remove(issue)
        if len(almost_found_issues) > 0:
            self.log.debug("Some issues matched Jira search but did not have identical subject strings")
            for search_subject in search_subjects:
                self.log.debug(f"{' ' * 5} search for: {search_subject}")
            for iss in almost_found_issues:
                self.log.debug(f"{iss.key:10s} found: {iss.fields.summary}")
            self.log.debug("")
        return found_issues

    def _get_fields(self):
        if self._fields is None:
            self._fields = self.jira_conn.fields()
        return self._fields

    def _get_field_map_name_to_id(self) -> dict[str, str]:
        field_map = {}
        fields = self.jira_conn.fields()
        for field in self._get_fields():
            field_map[field['name']] = field['id']
        return field_map

    def _get_field_id_set(self) -> set[str]:
        field_id_set = set()
        for field in self._get_fields():
            field_id_set.add(field['id'])
        return field_id_set

    def _get_teams(self) -> dict[str, int]:
        if self._teams_map is None:
            url = f"{self.jira_conn.server_url}/rest/teams/1.0/teams/find"

            # Use the library's built-in session which handles authentication headers
            response = self.jira_conn._session.post(
                url,
                data={'query': "", 'excludedIds': [], 'maxResults': 200},
                headers={
                    'Accept': 'application/json',
                }
            )

            self._teams_map = {}
            if response.status_code == 200:
                teams = response.json().get('teams', [])
                for team in teams:
                    self._teams_map[team['title']] = team['id']
            else:
                self.log.error(f"Error getting teams: {response.status_code}\n{response.content}")
        return self._teams_map

    def send(
            self,
            subject: str,
            message: str,
            sensitive_message: str = None,
            attachment: Optional[NotifierAttachment] = None,
            throw_exception: bool = False,
            labels: Optional[List[str]] = None,
            priority: Optional[str] = None,
            custom_fields: Optional[Dict[str, Any]] = None,
            subject_alternates: Optional[Iterable[str]] = None,
            **kwargs
    ):
        """
        Log a Jira issue

        If it can't be delivered, it is retried in the background
        (see :meth:`bi_etl.notifiers.notifier_retry.NotifierRetryMixin.send`).

        To use special formatting codes please see
        https://jira.atlassian.com/secure/WikiRendererHelpAction.jspa?section=all

        :param subject:
        :param message:
        :param sensitive_message:
        :param attachment:
        :param throw_exception:
            True to raise the exception if a synchronous send fails instead of queuing it for retry.
        :param labels:  Optional list of labels to apply to the issue. Only used for new issues.
        :param priority:  Optional priority apply to the issue. Only used for new issues.
        :param custom_fields:
            Optional dictionary of custom Jira fields to apply to the issue.
            Only used for new issues.
        :param subject_alternates:
            Optional iterable of other subject values to search for existing issues.
            This is useful if you change the subject value but want to be able to find
            existing issues with the old name.
        :return:
        :raises ValueError: If subject is None. This is raised immediately and is never retried.
        """
        if subject is None:
            # Checked here as well as in _raw_send because a retry can't fix this
            raise ValueError(f"Jira notifier requires a valid subject. Message was {message}")
        super().send(
            subject,
            message,
            sensitive_message,
            attachment,
            throw_exception,
            labels=labels,
            priority=priority,
            custom_fields=custom_fields,
            subject_alternates=subject_alternates,
            **kwargs
        )

    def _raw_send(
            self,
            subject: str,
            message: str,
            sensitive_message: str = None,
            attachment: Optional[NotifierAttachment] = None,
            labels: Optional[List[str]] = None,
            priority: Optional[str] = None,
            custom_fields: Optional[Dict[str, Any]] = None,
            subject_alternates: Optional[Iterable[str]] = None,
            **kwargs
    ):
        """
        Create or update the Jira issue. Called by :meth:`send` (see the notifier retry mixin).

        See :meth:`send` for the parameters.
        """
        self.warn_kwargs(**kwargs)
        if subject is None:
            raise ValueError(f"Jira notifier requires a valid subject. Message was {message}")
        else:
            subject = self.subject_prefix + subject.strip()
        self.log.debug(f'subject={subject}')
        self.log.debug(f'message={message}')

        if message is None or message == '':
            message = "_No Description Provided_"

        main_message_parts = [message]
        if sensitive_message is not None and self.config_section.include_sensitive:
            main_message_parts.append(sensitive_message)
        main_message = '\n'.join(main_message_parts)

        message_parts = [
            self.begin_auto_line,
        ]
        if self.config_section.add_date_to_message:
            message_parts.append(f"Content from: {datetime.now().isoformat()}")

        if self.config_section.update_description:
            if self.config_section.track_incident_count:
                message_parts.append(f"{self.config_section.incident_count_prefix}1")

        message_parts.append(main_message)

        message_parts.append(self.end_auto_line)

        existing_issues = self.search(subject, subject_alternates)
        if len(existing_issues) > 1:
            self.log.warning(f"Found multiple open issues with subject {subject}. Finding newest...")
            newest_case_number = 0
            newest_iss = None
            for iss in existing_issues:
                case_number = iss.key
                self.log.info(f"One of multiple existing open cases is {case_number}.")
                # Fixed the issue in the file by getting the int value for case_number
                proj_code, case_num = case_number.split('-')
                case_num_int = int(case_num)
                if case_num_int > newest_case_number:
                    newest_case_number = case_num_int
                    newest_iss = iss
            existing_issues = [newest_iss]
            # Allow the section below to comment on the newest issue

        if len(existing_issues) == 1:
            iss = list(existing_issues)[0]

            case_number = iss.key
            self.log.info(f"Found existing open case {case_number}.")

            if attachment is not None:
                if self.config_section.update_description or self.comment_on_each_instance:
                    self.cleanup_attachments(
                        issue=iss,
                        keep_first_attachment=self.config_section.keep_first_attachment,
                        # Keep one less recent attachment since we are about to add one
                        recent_attachments_to_keep=self.config_section.recent_attachments_to_keep - 1,

                    )
                    attachment_object = self.add_attachment(iss, attachment)
                    self.log.debug(f"Created attachment {attachment_object}")

            if self.config_section.update_description:
                self.update_description(iss, message_parts)

            if self.comment_on_each_instance:
                # Cleanup existing comments and attachments
                self.cleanup_comments(
                    issue=iss,
                    keep_first_comment=self.config_section.keep_first_comment,
                    # Keep one less recent comment since we are about to add one
                    recent_comments_to_keep=self.config_section.recent_comments_to_keep - 1,
                )
                message_parts.insert(0, "New occurrence with message(s):")
                if main_message != '':
                    self.jira_conn.add_comment(iss, main_message)
                    self.log.info(f"Added comment to case {case_number}.")
        else:
            description = '\n'.join(message_parts)

            issue_dict = {
                'project': {'key': self.project},
                'summary': subject,
                'description': description,
            }
            if self.issue_type is not None:
                issue_dict['issuetype'] = {'name': self.issue_type}

            if priority is not None:
                issue_dict['priority'] = {'id': self.get_priority_id(priority)}
            elif self.priority_id:
                issue_dict['priority'] = {'id': self.priority_id}

            if self.component:
                issue_dict['components'] = [{'name': self.component}, ]

            if labels is not None:
                issue_dict['labels'] = labels
            elif self.config_section.labels is not None:
                issue_dict['labels'] = self.config_section.labels

            # Issue parent
            if self.config_section.parent_issue is not None:
                issue_dict['parent'] = {'key': self.config_section.parent_issue}

            # Epic
            if self.config_section.epic_id is not None:
                # Note: We might call these get methods more than once but cache the 1st result
                field_map_name_to_id = self._get_field_map_name_to_id()
                try:
                    epic_field_id = field_map_name_to_id['Epic Link']
                except KeyError:
                    raise ValueError(
                        f"'Epic Link' field not found. "
                        f"Valid fields are {list(field_map_name_to_id.keys())}"
                    )
                issue_dict[epic_field_id] = self.config_section.epic_id

            if self.config_section.team_name is not None:
                # Note: We might call these get methods more than once but cache the 1st result
                field_map_name_to_id = self._get_field_map_name_to_id()
                valid_teams_dict = self._get_teams()
                try:
                    team_id = valid_teams_dict[self.config_section.team_name]
                except KeyError:
                    raise ValueError(
                        f"Team name {self.config_section.team_name} is not valid. "
                        f"Valid teams are {list(valid_teams_dict.keys())}"
                    )

                try:
                    team_field_id = field_map_name_to_id['Team']
                except KeyError:
                    raise ValueError(
                        f"'Team' field not found. "
                        f"Valid fields are {list(field_map_name_to_id.keys())}"
                    )
                # noinspection PyTypeChecker
                issue_dict[team_field_id] = str(team_id)

            custom_field_dict = {}
            if self.config_section.custom_field_default_values:
                custom_field_dict.update(self.config_section.custom_field_default_values)

            if custom_fields is not None:
                custom_field_dict.update(custom_fields)

            custom_field_dict_by_id = {}
            if len(custom_field_dict) > 0:
                # Note: We might call these get methods more than once but cache the 1st result
                field_map_name_to_id = self._get_field_map_name_to_id()
                field_id_set = self._get_field_id_set()
                for custom_field_name, value in custom_field_dict.items():
                    try:
                        issue_dict[field_map_name_to_id[custom_field_name]] = value
                    except KeyError:
                        if custom_field_name in field_id_set:
                            # It wasn't a field name but rather a field ID
                            issue_dict[custom_field_name] = value
                        else:
                            self.log.warning(
                                f"Custom field {custom_field_name} is not a valid field name or id. Skipped."
                            )

            self.log.debug(f'issue_dict={issue_dict}')

            new_issue = self.jira_conn.create_issue(fields=issue_dict)
            case_number = new_issue.key
            self.log.info(f"Created new case {case_number}")

            if attachment is not None:
                attachment_object = self.add_attachment(new_issue, attachment)
                self.log.debug(f"Created attachment {attachment_object}")

            # If we want to keep the first incident message it needs to be in a comment
            # Note: We could disable this if update_description is false.
            #       However, the update_description setting could be later changed.
            #       There isn't a good way to go back and add the comment with the correct date.
            #       So best to just add it with the new issue
            if self.config_section.keep_first_comment:
                if main_message != '':
                    self.jira_conn.add_comment(new_issue, main_message)
