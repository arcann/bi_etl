import io
import logging
from types import SimpleNamespace
from unittest import mock

import pytest
from jira.exceptions import JIRAError

from bi_etl.config.notifiers_config import JiraNotifier
from bi_etl.notifiers import Jira
from bi_etl.notifiers.notifier_base import NotifierAttachment

PRIORITIES = [SimpleNamespace(name='Low', id='1'), SimpleNamespace(name='High', id='2')]
FIELDS = [
    {'name': 'Epic Link', 'id': 'customfield_10'},
    {'name': 'Team', 'id': 'customfield_20'},
    {'name': 'Severity', 'id': 'customfield_30'},
    {'name': 'Summary', 'id': 'summary'},
]


def _jira_config(**kwargs) -> JiraNotifier:
    values = dict(
        server='https://jira.example.net',
        project='TEST',
        user_id='jira_user',
        password_source='CONFIG_FILE',
        raw_password='secret',
        validate_password_on_load=False,
        retry_enabled=False,
    )
    values.update(kwargs)
    return JiraNotifier(**values)


def _jira(**config_kwargs):
    """Build a Jira notifier whose connection is a mock. Returns the notifier and the mock connection."""
    with mock.patch('jira.client.JIRA') as jira_class:
        conn = jira_class.return_value
        conn.priorities.return_value = PRIORITIES
        conn.fields.return_value = FIELDS
        conn.server_url = 'https://jira.example.net'
        conn.search_issues.return_value = []
        notifier = Jira(_jira_config(**config_kwargs))
    return notifier, conn


def _issue(key='TEST-1', summary='Subject', description='', attachments=(), comments=()):
    issue = mock.MagicMock(name=f'issue {key}')
    issue.key = key
    issue.fields.summary = summary
    issue.fields.description = description
    issue.fields.attachment = list(attachments)
    issue.fields.comment.comments = list(comments)
    return issue


def _authored(author_name: str, name: str = 'item'):
    item = mock.MagicMock(name=name)
    item.author.name = author_name
    item.created = '2026-01-01'
    return item


def _created_fields(conn) -> dict:
    return conn.create_issue.call_args.kwargs['fields']


class TestJiraInit:
    def test_connects_with_server_and_basic_auth(self):
        with mock.patch('jira.client.JIRA') as jira_class:
            Jira(_jira_config())

        jira_class.assert_called_once_with({'server': 'https://jira.example.net'}, basic_auth=('jira_user', 'secret'))

    def test_captcha_challenge_is_a_runtime_error(self):
        with mock.patch('jira.client.JIRA') as jira_class:
            jira_class.side_effect = JIRAError(status_code=403, text='CAPTCHA_CHALLENGE; please log in on the web')

            with pytest.raises(RuntimeError, match='CAPTCHA CHALLENGE'):
                Jira(_jira_config())

    def test_other_login_errors_are_raised(self, caplog):
        with mock.patch('jira.client.JIRA') as jira_class:
            jira_class.side_effect = JIRAError(status_code=401, text='bad credentials')

            with caplog.at_level(logging.ERROR):
                with pytest.raises(JIRAError):
                    Jira(_jira_config())

        assert 'Error connecting to JIRA' in caplog.text

    def test_priority_is_looked_up_by_name(self):
        notifier, conn = _jira(priority='High')

        assert notifier.priority_id == '2'

    def test_no_priority(self):
        notifier, conn = _jira()

        assert notifier.priority_id is None
        conn.priorities.assert_not_called()

    def test_unknown_priority_is_an_error(self):
        with pytest.raises(ValueError, match='Priority Urgent not found'):
            _jira(priority='Urgent')

    def test_get_priority_id(self):
        notifier, conn = _jira()

        assert notifier.get_priority_id('Low') == '1'
        with pytest.raises(ValueError, match='Priority Medium not found'):
            notifier.get_priority_id('Medium')

    def test_settings_from_config(self):
        notifier, conn = _jira(
            subject_prefix='[PRE] ',
            component='Loads',
            issue_type='Task',
            comment_on_each_instance=False,
            exclude_statuses=['Closed', 'Done'],
            auto_header_color='FF0000',
        )

        assert notifier.project == 'TEST'
        assert notifier.subject_prefix == '[PRE] '
        assert notifier.component == 'Loads'
        assert notifier.issue_type == 'Task'
        assert notifier.comment_on_each_instance is False
        assert notifier.exclude_statuses_filter == '"Closed","Done"'
        assert notifier.begin_auto_line == f'{{color:#FF0000}} {notifier.begin_auto_search_part} {{color}}'
        assert notifier.end_auto_line == f'{{color:#FF0000}} {notifier.end_auto_search_part} {{color}}'

    def test_retry_setting_comes_from_config(self):
        assert _jira(retry_enabled=True)[0].retry_enabled is True
        assert _jira(retry_enabled=False)[0].retry_enabled is False


class TestJiraAddAttachment:
    def test_attachment_is_added_to_the_issue(self):
        notifier, conn = _jira()
        issue = _issue()
        attachment = NotifierAttachment(b'file data', filename='report.txt')

        result = notifier.add_attachment(issue, attachment)

        call = conn.add_attachment.call_args
        assert call.kwargs['issue'] is issue
        assert call.kwargs['filename'] == 'report.txt'
        assert call.kwargs['attachment'].read() == b'file data'
        assert result is conn.add_attachment.return_value

    def test_tuple_attachment_is_deprecated_but_works(self):
        notifier, conn = _jira()

        with pytest.warns(UserWarning, match='deprecated'):
            notifier.add_attachment(_issue(), (io.BytesIO(b'old style'), 'old.txt'))

        call = conn.add_attachment.call_args
        assert call.kwargs['filename'] == 'old.txt'
        assert call.kwargs['attachment'].read() == b'old style'


class TestJiraCleanup:
    @staticmethod
    def _items(count: int, other_user_count: int = 1):
        """User items numbered from the oldest, followed by the items from another user."""
        mine = [_authored('jira_user', name=f'mine {i}') for i in range(1, count + 1)]
        others = [_authored('someone_else', name=f'other {i}') for i in range(1, other_user_count + 1)]
        return mine, others

    @pytest.mark.parametrize('method', ['cleanup_attachments', 'cleanup_comments'])
    @pytest.mark.parametrize(
        'keep_first, recent, expected_kept',
        [
            (True, 2, [1, 4, 5]),
            (True, 1, [1, 5]),
            (False, 2, [4, 5]),
            (True, 0, [1]),
            (False, 0, []),
        ],
    )
    def test_cleanup_keeps_first_and_recent_items_of_the_bot_user(self, method, keep_first, recent, expected_kept):
        notifier, conn = _jira()
        mine, others = self._items(5)
        if method == 'cleanup_attachments':
            issue = _issue(attachments=mine + others)
            kwargs = dict(keep_first_attachment=keep_first, recent_attachments_to_keep=recent)
        else:
            issue = _issue(comments=others[:1] + mine + others[1:])
            kwargs = dict(keep_first_comment=keep_first, recent_comments_to_keep=recent)

        getattr(notifier, method)(issue, **kwargs)

        deleted = [i for i, item in enumerate(mine, start=1) if item.delete.called]
        assert deleted == [i for i in range(1, 6) if i not in expected_kept]
        # Items from other users are never deleted
        assert not any(item.delete.called for item in others)

    @pytest.mark.parametrize('method, kwargs', [
        ('cleanup_attachments', dict(keep_first_attachment=False, recent_attachments_to_keep=0)),
        ('cleanup_comments', dict(keep_first_comment=False, recent_comments_to_keep=0)),
    ])
    def test_cleanup_without_items_from_the_bot_user_does_nothing(self, method, kwargs):
        notifier, conn = _jira()
        others = [_authored('someone_else')]
        issue = _issue(attachments=others, comments=others)

        getattr(notifier, method)(issue, **kwargs)

        assert not others[0].delete.called


class TestJiraUpdateDescription:
    def _description(self, notifier, count_line='Count of incidents: 3'):
        return '\n'.join([
            'Manual text before',
            notifier.begin_auto_line,
            'Content from: old date',
            count_line,
            'old message',
            notifier.end_auto_line,
            'Manual text after',
        ])

    def _new_parts(self, notifier):
        return [notifier.begin_auto_line, 'Count of incidents: 1', 'new message', notifier.end_auto_line]

    def test_automatic_section_is_replaced_and_count_is_incremented(self):
        notifier, conn = _jira()
        issue = _issue(description=self._description(notifier))

        notifier.update_description(issue, self._new_parts(notifier))

        new_description = issue.update.call_args.kwargs['description']
        assert 'new message' in new_description
        assert 'Count of incidents: 4' in new_description
        assert 'old message' not in new_description
        assert 'Count of incidents: 3' not in new_description
        assert new_description.index('Manual text before') < new_description.index('new message')
        assert new_description.index('new message') < new_description.index('Manual text after')

    def test_unreadable_previous_count(self):
        notifier, conn = _jira()
        issue = _issue(description=self._description(notifier, count_line='Count of incidents: lots'))

        notifier.update_description(issue, self._new_parts(notifier))

        assert 'Count of incidents: Error' in issue.update.call_args.kwargs['description']

    def test_count_is_left_alone_if_not_tracked(self):
        notifier, conn = _jira(track_incident_count=False)
        issue = _issue(description=self._description(notifier))

        notifier.update_description(issue, self._new_parts(notifier))

        assert 'Count of incidents: 1' in issue.update.call_args.kwargs['description']

    def test_description_without_an_automatic_section_is_kept(self):
        notifier, conn = _jira()
        issue = _issue(description='Only manual text')

        notifier.update_description(issue, self._new_parts(notifier))

        new_description = issue.update.call_args.kwargs['description']
        assert new_description.startswith('Only manual text')
        assert 'new message' in new_description


class TestJiraSearch:
    def test_jql_uses_project_status_filter_and_escaped_subject(self):
        notifier, conn = _jira(exclude_statuses=['Closed', 'Done'])

        notifier.search('Load: a+b (c)')

        conn.search_issues.assert_called_once_with(
            'project="TEST" AND summary~"Load  a b  c " AND status not in ("Closed","Done")'
        )

    def test_only_exact_subject_matches_are_returned(self):
        notifier, conn = _jira()
        exact = _issue('TEST-1', 'Subject')
        stemmed = _issue('TEST-2', 'Subject with more words')
        conn.search_issues.return_value = [exact, stemmed]

        assert notifier.search('Subject') == {exact}

    def test_summary_whitespace_is_ignored(self):
        notifier, conn = _jira()
        exact = _issue('TEST-1', '  Subject  ')
        conn.search_issues.return_value = [exact]

        assert notifier.search('Subject') == {exact}

    def test_alternate_subjects_are_searched_too(self):
        notifier, conn = _jira()
        current = _issue('TEST-1', 'New subject')
        old = _issue('TEST-2', 'Old subject')
        conn.search_issues.side_effect = [[current], [old]]

        found = notifier.search('New subject', subject_alternates=['Old subject'])

        assert found == {current, old}
        assert conn.search_issues.call_count == 2

    def test_no_matches(self):
        notifier, conn = _jira()

        assert notifier.search('Subject') == set()

    def test_issue_found_by_one_subject_is_not_reported_as_a_near_match_for_another(self):
        notifier, conn = _jira()
        issue = _issue('TEST-1', 'New subject')
        # The same issue comes back for the alternate subject search, where it is not an exact match
        conn.search_issues.side_effect = [[issue], [issue]]

        found = notifier.search('New subject', subject_alternates=['Old subject'])

        assert found == {issue}

    def test_raw_send_also_requires_a_subject(self):
        notifier, conn = _jira()

        with pytest.raises(ValueError, match='valid subject'):
            notifier._raw_send(None, 'The message')


class TestJiraFieldsAndTeams:
    def test_fields_are_only_requested_once(self):
        notifier, conn = _jira()
        conn.fields.reset_mock()

        assert notifier._get_fields() == FIELDS
        assert notifier._get_fields() == FIELDS

        conn.fields.assert_called_once()

    def test_field_maps(self):
        notifier, conn = _jira()

        assert notifier._get_field_map_name_to_id() == {f['name']: f['id'] for f in FIELDS}
        assert notifier._get_field_id_set() == {f['id'] for f in FIELDS}

    def test_teams_are_requested_once(self):
        notifier, conn = _jira()
        conn._session.post.return_value = SimpleNamespace(
            status_code=200,
            json=lambda: {'teams': [{'title': 'Team A', 'id': 7}, {'title': 'Team B', 'id': 8}]},
        )

        assert notifier._get_teams() == {'Team A': 7, 'Team B': 8}
        assert notifier._get_teams() == {'Team A': 7, 'Team B': 8}

        conn._session.post.assert_called_once()
        assert conn._session.post.call_args.args[0] == 'https://jira.example.net/rest/teams/1.0/teams/find'

    def test_team_request_failure_is_logged(self, caplog):
        notifier, conn = _jira()
        conn._session.post.return_value = SimpleNamespace(status_code=403, content=b'forbidden')

        with caplog.at_level(logging.ERROR):
            assert notifier._get_teams() == {}

        assert 'Error getting teams: 403' in caplog.text


class TestJiraSendNewIssue:
    @staticmethod
    def _notifier(**config_kwargs):
        notifier, conn = _jira(**config_kwargs)
        conn.create_issue.return_value = _issue('TEST-9')
        return notifier, conn

    def test_minimal_issue(self):
        notifier, conn = self._notifier()

        notifier.send('Subject', 'The message')

        fields = _created_fields(conn)
        assert fields['project'] == {'key': 'TEST'}
        assert fields['summary'] == 'Subject'
        assert fields['issuetype'] == {'name': 'Bug'}
        description_lines = fields['description'].split('\n')
        assert description_lines[0] == notifier.begin_auto_line
        assert description_lines[1].startswith('Content from: ')
        assert description_lines[2:] == ['Count of incidents: 1', 'The message', notifier.end_auto_line]
        for optional in ('priority', 'components', 'labels', 'parent'):
            assert optional not in fields

    def test_subject_is_prefixed_and_stripped(self):
        notifier, conn = self._notifier(subject_prefix='[PRE] ')

        notifier.send('  Subject  ', 'The message')

        assert _created_fields(conn)['summary'] == '[PRE] Subject'
        assert 'summary~"[PRE] Subject"'.replace('[', ' ').replace(']', ' ') in conn.search_issues.call_args.args[0]

    def test_missing_subject_is_an_error(self):
        notifier, conn = self._notifier()

        with pytest.raises(ValueError, match='valid subject'):
            notifier.send(None, 'The message')

        conn.create_issue.assert_not_called()

    @pytest.mark.parametrize('message', [None, ''])
    def test_empty_message_gets_placeholder_text(self, message):
        notifier, conn = self._notifier()

        notifier.send('Subject', message)

        assert '_No Description Provided_' in _created_fields(conn)['description']

    def test_sensitive_message_is_included_by_default(self):
        notifier, conn = self._notifier()

        notifier.send('Subject', 'The message', sensitive_message='the secret')

        assert 'The message\nthe secret' in _created_fields(conn)['description']

    def test_sensitive_message_can_be_excluded(self):
        notifier, conn = self._notifier(include_sensitive=False)

        notifier.send('Subject', 'The message', sensitive_message='the secret')

        assert 'the secret' not in _created_fields(conn)['description']

    def test_date_and_count_lines_can_be_turned_off(self):
        notifier, conn = self._notifier(add_date_to_message=False, update_description=False, track_incident_count=False)

        notifier.send('Subject', 'The message')

        assert _created_fields(conn)['description'].split('\n') == [
            notifier.begin_auto_line, 'The message', notifier.end_auto_line
        ]

    def test_priority_from_config_and_per_send_override(self):
        notifier, conn = self._notifier(priority='High')

        notifier.send('Subject', 'The message')
        assert _created_fields(conn)['priority'] == {'id': '2'}

        notifier.send('Subject', 'The message', priority='Low')
        assert _created_fields(conn)['priority'] == {'id': '1'}

    def test_component_issue_type_and_parent_from_config(self):
        notifier, conn = self._notifier(component='Loads', issue_type='Task', parent_issue='TEST-1')

        notifier.send('Subject', 'The message')

        fields = _created_fields(conn)
        assert fields['components'] == [{'name': 'Loads'}]
        assert fields['issuetype'] == {'name': 'Task'}
        assert fields['parent'] == {'key': 'TEST-1'}

    def test_labels_from_config_and_per_send_override(self):
        notifier, conn = self._notifier(labels=['config_label'])

        notifier.send('Subject', 'The message')
        assert _created_fields(conn)['labels'] == ['config_label']

        notifier.send('Subject', 'The message', labels=['send_label'])
        assert _created_fields(conn)['labels'] == ['send_label']

    def test_epic(self):
        notifier, conn = self._notifier(epic_id='EPIC-1')

        notifier.send('Subject', 'The message')

        assert _created_fields(conn)['customfield_10'] == 'EPIC-1'

    def test_epic_link_field_must_exist(self):
        notifier, conn = self._notifier(epic_id='EPIC-1')
        conn.fields.return_value = [{'name': 'Summary', 'id': 'summary'}]

        with pytest.raises(ValueError, match="'Epic Link' field not found"):
            notifier.send('Subject', 'The message')

    def test_team(self):
        notifier, conn = self._notifier(team_name='Team A')
        conn._session.post.return_value = SimpleNamespace(
            status_code=200, json=lambda: {'teams': [{'title': 'Team A', 'id': 7}]}
        )

        notifier.send('Subject', 'The message')

        assert _created_fields(conn)['customfield_20'] == '7'

    def test_team_must_exist(self):
        notifier, conn = self._notifier(team_name='Team Z')
        conn._session.post.return_value = SimpleNamespace(
            status_code=200, json=lambda: {'teams': [{'title': 'Team A', 'id': 7}]}
        )

        with pytest.raises(ValueError, match='Team name Team Z is not valid'):
            notifier.send('Subject', 'The message')

    def test_team_field_must_exist(self):
        notifier, conn = self._notifier(team_name='Team A')
        conn.fields.return_value = [{'name': 'Summary', 'id': 'summary'}]
        conn._session.post.return_value = SimpleNamespace(
            status_code=200, json=lambda: {'teams': [{'title': 'Team A', 'id': 7}]}
        )

        with pytest.raises(ValueError, match="'Team' field not found"):
            notifier.send('Subject', 'The message')

    def test_custom_fields_by_name_or_id_with_config_defaults(self, caplog):
        notifier, conn = self._notifier(custom_field_default_values={'Severity': 'Low'})

        with caplog.at_level(logging.WARNING):
            notifier.send(
                'Subject',
                'The message',
                custom_fields={'Summary': 'by name', 'customfield_30': 'by id', 'No Such Field': 1},
            )

        fields = _created_fields(conn)
        # The send value for the same field (found by id) replaces the default found by name
        assert fields['customfield_30'] == 'by id'
        assert fields['summary'] == 'by name'
        assert 'No Such Field' not in fields
        assert 'Custom field No Such Field is not a valid field name or id' in caplog.text

    def test_attachment_is_added_to_the_new_issue(self):
        notifier, conn = self._notifier()
        new_issue = conn.create_issue.return_value

        notifier.send('Subject', 'The message', attachment=NotifierAttachment(b'file data', filename='report.txt'))

        call = conn.add_attachment.call_args
        assert call.kwargs['issue'] is new_issue
        assert call.kwargs['filename'] == 'report.txt'

    def test_first_comment_is_kept_by_default(self):
        notifier, conn = self._notifier()
        new_issue = conn.create_issue.return_value

        notifier.send('Subject', 'The message')

        conn.add_comment.assert_called_once_with(new_issue, 'The message')

    def test_no_first_comment_if_not_kept(self):
        notifier, conn = self._notifier(keep_first_comment=False)

        notifier.send('Subject', 'The message')

        conn.add_comment.assert_not_called()

    def test_extra_arguments_are_warned_about(self, caplog):
        notifier, conn = self._notifier()

        with caplog.at_level(logging.WARNING):
            notifier.send('Subject', 'The message', unexpected=1)

        assert 'Extra arguments not used by this notifier (1)' in caplog.text


class TestJiraSendExistingIssue:
    @staticmethod
    def _notifier(existing, **config_kwargs):
        notifier, conn = _jira(**config_kwargs)
        conn.search_issues.return_value = existing
        return notifier, conn

    def _existing(self, notifier, **kwargs):
        description = '\n'.join(
            ['Manual', notifier.begin_auto_line, 'Count of incidents: 2', 'old message', notifier.end_auto_line]
        )
        return _issue(description=description, **kwargs)

    def test_description_and_comment_are_updated(self):
        notifier, conn = _jira()
        issue = self._existing(notifier)
        conn.search_issues.return_value = [issue]

        notifier.send('Subject', 'new message')

        conn.create_issue.assert_not_called()
        description = issue.update.call_args.kwargs['description']
        assert 'new message' in description and 'old message' not in description
        assert 'Count of incidents: 3' in description
        conn.add_comment.assert_called_once_with(issue, 'new message')

    def test_no_comment_if_not_requested(self):
        notifier, conn = _jira(comment_on_each_instance=False)
        issue = self._existing(notifier)
        conn.search_issues.return_value = [issue]

        notifier.send('Subject', 'new message')

        issue.update.assert_called_once()
        conn.add_comment.assert_not_called()

    def test_description_is_left_alone_if_updates_are_off(self):
        notifier, conn = _jira(update_description=False, track_incident_count=False)
        issue = self._existing(notifier)
        conn.search_issues.return_value = [issue]

        notifier.send('Subject', 'new message')

        issue.update.assert_not_called()
        conn.add_comment.assert_called_once_with(issue, 'new message')

    def test_old_attachments_are_cleaned_up_before_the_new_one_is_added(self):
        notifier, conn = _jira()
        mine = [_authored('jira_user', name=f'mine {i}') for i in range(1, 4)]
        issue = self._existing(notifier, attachments=mine)
        conn.search_issues.return_value = [issue]

        notifier.send('Subject', 'new message', attachment=NotifierAttachment(b'file data', filename='new.txt'))

        # keep_first_attachment is True and one recent slot is for the new attachment
        assert [item.delete.called for item in mine] == [False, True, True]
        assert conn.add_attachment.call_args.kwargs['issue'] is issue

    def test_attachment_is_not_added_if_nothing_would_clean_it_up(self):
        notifier, conn = _jira(update_description=False, track_incident_count=False, comment_on_each_instance=False)
        issue = self._existing(notifier)
        conn.search_issues.return_value = [issue]

        notifier.send('Subject', 'new message', attachment=NotifierAttachment(b'file data', filename='new.txt'))

        conn.add_attachment.assert_not_called()

    def test_old_comments_are_cleaned_up_before_the_new_one_is_added(self):
        notifier, conn = _jira(recent_comments_to_keep=2)
        mine = [_authored('jira_user', name=f'mine {i}') for i in range(1, 5)]
        issue = self._existing(notifier, comments=mine)
        conn.search_issues.return_value = [issue]

        notifier.send('Subject', 'new message')

        # keep_first_comment is True and one of the two recent slots is for the new comment
        assert [item.delete.called for item in mine] == [False, True, True, False]

    def test_newest_issue_is_used_if_there_are_several(self, caplog):
        notifier, conn = _jira()
        older = self._existing(notifier, key='TEST-9')
        newest = self._existing(notifier, key='TEST-12')
        conn.search_issues.return_value = [older, newest]

        with caplog.at_level(logging.WARNING):
            notifier.send('Subject', 'new message')

        assert 'Found multiple open issues' in caplog.text
        newest.update.assert_called_once()
        older.update.assert_not_called()
        conn.add_comment.assert_called_once_with(newest, 'new message')