# SPDX-License-Identifier: Apache-2.0
# Copyright (C) 2026 OKTET Labs Ltd. All rights reserved.

from drf_spectacular.utils import extend_schema_field, extend_schema_serializer
from rest_framework import serializers

from bublik.data.models import IssueCategory, IssueState, RuleResultOrigin
from bublik.data.serializers.issue import DistinctListField


class ResultListQuerySerializer(serializers.Serializer):
    parent_id = serializers.IntegerField(required=False)
    test_name = serializers.CharField(required=False)
    start_exec_seqno = serializers.IntegerField(required=False)
    results = serializers.CharField(required=False)
    result_properties = serializers.CharField(required=False)
    requirements = serializers.CharField(required=False)
    issue = serializers.CharField(required=False)
    categories = serializers.CharField(
        required=False,
        help_text="';'-separated classification categories of the stamps on the results.",
    )


class ResultKeySerializer(serializers.Serializer):
    name = serializers.CharField()
    url = serializers.CharField(allow_null=True)


class ExpectedResultSerializer(serializers.Serializer):
    result_type = serializers.CharField(allow_null=True)
    verdicts = serializers.ListField(child=serializers.CharField())
    keys = ResultKeySerializer(many=True)
    notes = serializers.ListField(child=serializers.CharField())


class ObtainedResultSerializer(serializers.Serializer):
    result_type = serializers.CharField(allow_null=True)
    verdicts = serializers.ListField(child=serializers.CharField())


class ResultIssueSerializer(serializers.Serializer):
    """One RuleResult stamp on a result - see build_rule_result_info()."""

    issue_id = serializers.IntegerField()
    issue_title = serializers.CharField()
    issue_state = serializers.ChoiceField(choices=IssueState.choices)
    bug_key = serializers.CharField(allow_null=True)
    bug_url = serializers.CharField(allow_null=True)
    category = serializers.ChoiceField(choices=IssueCategory.choices)
    expected = serializers.BooleanField(allow_null=True)
    rule_result_id = serializers.IntegerField()
    rule_id = serializers.IntegerField()
    origin = serializers.ChoiceField(choices=RuleResultOrigin.choices)


class ResultDetailsSerializer(serializers.Serializer):
    name = serializers.CharField()
    path = serializers.CharField(allow_null=True)
    result_id = serializers.IntegerField()
    run_id = serializers.IntegerField()
    project_id = serializers.IntegerField()
    project_name = serializers.CharField()
    iteration_id = serializers.IntegerField()
    start = serializers.DateTimeField(allow_null=True)
    obtained_result = ObtainedResultSerializer()
    expected_results = ExpectedResultSerializer(many=True)
    artifacts = serializers.ListField(child=serializers.CharField())
    parameters = serializers.ListField(child=serializers.CharField())
    comments = serializers.ListField(child=serializers.CharField())
    requirements = serializers.ListField(child=serializers.CharField())
    has_error = serializers.BooleanField()
    has_measurements = serializers.BooleanField()
    issues = ResultIssueSerializer(many=True)
    effective_expected = serializers.BooleanField()


@extend_schema_serializer(many=False)
class ResultListResponseSerializer(serializers.Serializer):
    results = ResultDetailsSerializer(many=True)


class ResultRetrieveDetailsSerializer(ResultDetailsSerializer):
    objective = serializers.CharField(
        allow_blank=True,
        help_text='The objective of the result as the test gave it, empty if it has none.',
    )


class ResultRetrieveResponseSerializer(serializers.Serializer):
    result = ResultRetrieveDetailsSerializer()


class MetaValueSerializer(serializers.Serializer):
    id = serializers.IntegerField()
    name = serializers.CharField(allow_null=True)
    type = serializers.CharField()
    value = serializers.CharField(allow_null=True)
    hash = serializers.CharField()
    comment = serializers.CharField(allow_null=True)


class ResultArtifactsAndVerdictsResponseSerializer(serializers.Serializer):
    artifacts = MetaValueSerializer(many=True)
    verdicts = MetaValueSerializer(many=True)


class ResultMeasurementsResponseSerializer(serializers.Serializer):
    run_id = serializers.IntegerField(allow_null=True)
    iteration_id = serializers.IntegerField()
    charts = serializers.ListField(child=serializers.DictField())
    tables = serializers.ListField(child=serializers.DictField())


# What a new issue may be created with when classifying results under it.
NEW_ISSUE_FIELDS = ('title', 'description', 'bug_key')


@extend_schema_field(
    {
        'oneOf': [
            {'type': 'integer', 'description': 'ID of an existing Issue to reuse.'},
            {
                'type': 'object',
                'description': 'Data to create a new Issue.',
                'properties': {
                    'title': {'type': 'string'},
                    'description': {'type': 'string', 'nullable': True},
                    'bug_key': {
                        'type': 'string',
                        'nullable': True,
                        'description': 'External bug reference, e.g. ref://JIRA/FOO-123.',
                    },
                },
                'required': ['title'],
            },
        ],
    },
)
class IssueRefField(serializers.JSONField):
    """Accepts either an existing Issue ID or a payload to create a new one."""


class ClassifyMatcherSerializer(serializers.Serializer):
    """
    The matcher of a rule that `classify/options` gives, told by its test and
    its runs. Its values are compared with those of the results
    exactly, so they are taken as given, without trimming.
    """

    test_id = serializers.IntegerField(min_value=1)
    run_ids = serializers.ListField(
        child=serializers.IntegerField(min_value=1),
        allow_empty=False,
        help_text='The runs of the rule, as `classify/options` gives them.',
    )
    parameters = serializers.DictField(
        child=serializers.CharField(allow_blank=True, trim_whitespace=False),
    )
    # Null means the verdicts are ignored, for one rule. Otherwise they are the
    # verdict lists of the results ([] for none), for a rule per list.
    verdicts = serializers.ListField(
        child=serializers.ListField(child=serializers.CharField(trim_whitespace=False)),
        allow_empty=False,
        allow_null=True,
    )
    # A set of run tags, as in a rule: a tag given twice is rejected.
    tags = DistinctListField(child=serializers.CharField(trim_whitespace=False))


class ClassifyOptionsRequestSerializer(serializers.Serializer):
    result_ids = serializers.ListField(
        child=serializers.IntegerField(min_value=1),
        allow_empty=False,
        help_text='IDs of the results to classify; all of them from one project.',
    )

    def validate_result_ids(self, value):
        return list(dict.fromkeys(value))


class ClassifyRequestSerializer(ClassifyOptionsRequestSerializer):
    issue = IssueRefField(
        help_text='Existing issue ID, or {title, description?, bug_key?} to create a new one.',
    )
    categories = serializers.ListField(
        child=serializers.ChoiceField(choices=IssueCategory.choices),
        allow_empty=False,
        help_text='Categories to classify the results under; a rule is created for each.',
    )
    expected = serializers.BooleanField(required=False, allow_null=True)
    scope = serializers.ChoiceField(choices=['future', 'oneoff'], default='future')
    matchers = ClassifyMatcherSerializer(
        many=True,
        allow_empty=False,
        help_text=(
            'The matcher of each rule that `classify/options` gives, told by its test '
            'and runs, one per rule. Empty parameters or tags, and null verdicts, do '
            'not restrict the rule; verdict lists give a rule each.'
        ),
    )

    def validate_categories(self, value):
        # A repeated category would only repeat the same rule.
        return list(dict.fromkeys(value))

    def validate_issue(self, value):
        # A new issue's fields are validated in full by the view, once the
        # project (that of the classified result) is known. Those it has no
        # place for are refused here rather than ignored: a bug sent under
        # another name would leave the issue without its bug key. A project
        # may be sent, but the issue goes to that of the results anyway.
        # bool is a subclass of int, but `true` is not an issue ID.
        is_id = isinstance(value, int) and not isinstance(value, bool)
        is_id_str = isinstance(value, str) and value.isascii() and value.isdecimal()
        if isinstance(value, dict):
            unknown = sorted(set(value) - {*NEW_ISSUE_FIELDS, 'project'})
            if unknown:
                msg = (
                    f'Unknown fields of a new issue: {", ".join(unknown)}. '
                    f'It takes {", ".join(NEW_ISSUE_FIELDS)}, with the bug as '
                    'bug_key in ref://TRACKER/KEY form.'
                )
                raise serializers.ValidationError(msg)
            return value
        if is_id or is_id_str:
            return value
        msg = 'Expected an issue ID or an object with the new issue fields.'
        raise serializers.ValidationError(msg)


class ClassifyResponseSerializer(serializers.Serializer):
    issue_id = serializers.IntegerField()
    rule_ids = serializers.ListField(
        child=serializers.IntegerField(),
        help_text=(
            'The rules the results were stamped with: test by test, in the order the '
            'rules of classify/options, then by verdict list, in the order of the '
            'matcher, and then in the order of categories.'
        ),
    )


class ClassifyOptionsTagsSerializer(serializers.Serializer):
    default = serializers.ListField(
        child=serializers.CharField(),
        help_text='The important tags, which a rule usually contains.',
    )
    allowed = serializers.ListField(
        child=serializers.CharField(),
        help_text='The important and relevant tags; a rule may contain any of them.',
    )


class ClassifyOptionsRuleSerializer(serializers.Serializer):
    """
    A rule to classify a group of results of a test with, and what it may
    contain, so that a matcher can be checked against it before it is sent.
    """

    test_id = serializers.IntegerField()
    test_name = serializers.CharField()
    test_path = serializers.CharField()
    run_ids = serializers.ListField(
        child=serializers.IntegerField(),
        help_text=(
            'The runs of the group, in the order they first appear: those with the same '
            'important tags, or containing those of the group; with the test, they tell '
            'the rule in the matcher.'
        ),
    )
    result_ids = serializers.ListField(child=serializers.IntegerField())
    parameters = serializers.DictField(
        child=serializers.CharField(allow_blank=True),
        help_text=(
            'The parameters all the results of the group have: a rule may contain any '
            'part of them.'
        ),
    )
    verdicts = serializers.ListField(
        child=serializers.ListField(child=serializers.CharField()),
        help_text=(
            'The different verdict lists of the results of the group, in the order they '
            'first appear, each in order, [] for the results without verdicts: a matcher '
            'restricting the verdicts must give all of them, for a rule each.'
        ),
    )
    tags = ClassifyOptionsTagsSerializer(
        help_text=(
            'The important tags of the group and the important and relevant tags all '
            'its runs have.'
        ),
    )


class UnclassifyRequestSerializer(serializers.Serializer):
    rule_result_ids = serializers.ListField(
        child=serializers.IntegerField(min_value=1),
        allow_empty=False,
        help_text='The stamps to take off (`rule_result_id` of the issues of a result).',
    )

    def validate_rule_result_ids(self, value):
        return list(dict.fromkeys(value))


class UnclassifyResponseSerializer(serializers.Serializer):
    deleted_rule_result_ids = serializers.ListField(
        child=serializers.IntegerField(),
        help_text='The stamps that were taken off.',
    )
    deleted_rule_ids = serializers.ListField(
        child=serializers.IntegerField(),
        help_text='The rules left without stamps that were deleted.',
    )
    deleted_issue_ids = serializers.ListField(
        child=serializers.IntegerField(),
        help_text='The issues left without rules that were deleted.',
    )
