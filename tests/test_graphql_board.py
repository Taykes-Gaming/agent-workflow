import json
import unittest
from pathlib import Path
from unittest import mock

from wf.board import Board, GraphqlBoard, make_board
from wf.config import Config, Ref
from wf.gh import Gh, WfError


def _cfg(board_api="graphql", host="ghe.example.com"):
    return Config(
        owner="my-org",
        owner_type="org",
        number=7,
        repos={"app": "my-org/app"},
        fields={"status": "Status", "size": "Size", "model": "Model",
                "findings": "Review Findings", "rounds": "Fix Rounds", "ktokens": "Agent kTokens",
                "release": "Release"},
        status={"backlog": "Backlog", "ready": "Ready", "progress": "In progress",
                "blocked": "Blocked", "review": "In review", "done": "Done"},
        labels={"backlog": "backlog", "size_prefix": "effort:", "deploy_prefix": "deploy:"},
        path=Path(".workflow.toml"),
        board_api=board_api,
        host=host,
    )


class GhHostTest(unittest.TestCase):
    def test_gh_sets_gh_host_env_and_strips_ghes_api_v3_pagination(self):
        gh = Gh(host="ghe.example.com")
        proc = mock.Mock(stdout='HTTP/1.1 200 OK\n\n{"ok": true}', stderr="")
        with mock.patch("subprocess.run", return_value=proc) as run_mock:
            gh.get("/repos/my-org/app")
        self.assertEqual(run_mock.call_args.kwargs["env"]["GH_HOST"], "ghe.example.com")

        pages = [
            ([{"id": 1}], {"link": '<https://ghe.example.com/api/v3/projects/7/items?page=2>; rel="next"'}),
            ([{"id": 2}], {}),
        ]
        with mock.patch.object(gh, "call", side_effect=pages) as call_mock:
            self.assertEqual(gh.get_all("/projects/7/items"), [{"id": 1}, {"id": 2}])
        self.assertEqual([c.args for c in call_mock.call_args_list],
                         [("GET", "/projects/7/items"), ("GET", "/projects/7/items?page=2")])

    def test_github_com_leaves_env_none(self):
        gh = Gh(host="github.com")
        self.assertIsNone(gh.host)
        proc = mock.Mock(stdout='HTTP/1.1 200 OK\n\n{}', stderr="")
        with mock.patch("subprocess.run", return_value=proc) as run_mock:
            gh.get("/user")
        self.assertIsNone(run_mock.call_args.kwargs["env"])


class FakeGqlGh:
    def __init__(self):
        self.calls = []
        self.gql_responses = []
        self.rest_gets = {}

    def get(self, path):
        self.calls.append(("GET", path))
        return self.rest_gets[path]

    def graphql(self, query, **variables):
        self.calls.append(("GQL", query.strip().splitlines()[0], variables))
        return self.gql_responses.pop(0)


class GraphqlBoardTest(unittest.TestCase):
    def test_make_board_selects_backend(self):
        gh = FakeGqlGh()
        self.assertIsInstance(make_board(gh, _cfg("graphql")), GraphqlBoard)
        self.assertNotIsInstance(make_board(gh, _cfg("rest")), GraphqlBoard)
        self.assertIsInstance(make_board(gh, _cfg("rest")), Board)

    def test_fields_and_items_pagination_and_field_types(self):
        gh = FakeGqlGh()
        gh.gql_responses = [
            {"organization": {"projectV2": {"id": "PVT_1"}}},
            {"node": {"fields": {
                "pageInfo": {"hasNextPage": False, "endCursor": None},
                "nodes": [
                    {"id": "F_ST", "name": "Status", "dataType": "SINGLE_SELECT",
                     "options": [{"id": "O_RDY", "name": "Ready"}, {"id": "O_DONE", "name": "Done"}]},
                    {"id": "F_SZ", "name": "Size", "dataType": "SINGLE_SELECT", "options": [{"id": "O_S", "name": "S"}]},
                    {"id": "F_MD", "name": "Model", "dataType": "SINGLE_SELECT", "options": []},
                    {"id": "F_FN", "name": "Review Findings", "dataType": "NUMBER"},
                    {"id": "F_RN", "name": "Fix Rounds", "dataType": "NUMBER"},
                    {"id": "F_KT", "name": "Agent kTokens", "dataType": "NUMBER"},
                    {"id": "F_RL", "name": "Release", "dataType": "TEXT"},
                ],
            }}},
            {"node": {"items": {
                "pageInfo": {"hasNextPage": True, "endCursor": "C1"},
                "nodes": [
                    {"id": "I_DRAFT", "content": {"title": "draft"}, "fieldValues": {"nodes": []}},
                    {"id": "I_1",
                     "content": {"number": 12, "title": "Fix bug", "state": "OPEN", "createdAt": "2026-01-01T00:00:00Z",
                                 "repository": {"nameWithOwner": "my-org/app"},
                                 "labels": {"nodes": [{"name": "effort:S"}]}},
                     "fieldValues": {"nodes": [
                         {"field": {"id": "F_ST"}, "name": "Ready"},
                         {"field": {"id": "F_KT"}, "number": 42},
                         {"field": {"id": "F_RL"}, "text": "v1.2"},
                     ]}},
                ],
            }}},
            {"node": {"items": {
                "pageInfo": {"hasNextPage": False, "endCursor": None},
                "nodes": [
                    {"id": "I_2",
                     "content": {"number": 13, "title": "Second", "state": "CLOSED", "createdAt": "2026-01-02T00:00:00Z",
                                 "repository": {"nameWithOwner": "my-org/app"}, "labels": {"nodes": []}},
                     "fieldValues": {"nodes": []}},
                ],
            }}},
        ]
        b = GraphqlBoard(gh, _cfg())
        items = b.items()
        self.assertEqual(len(items), 2)
        self.assertEqual(items[0].id, "I_1")
        self.assertEqual(items[0].state, "open")
        self.assertEqual(items[0].values, {"status": "Ready", "ktokens": 42, "release": "v1.2"})
        self.assertEqual(items[1].state, "closed")
        self.assertEqual(b.option_id("status", "Ready"), "O_RDY")

    def test_add_item_set_fields_and_create_field(self):
        gh = FakeGqlGh()
        gh.rest_gets["/repos/my-org/app/issues/99"] = {
            "node_id": "I_NODE_99", "title": "New", "state": "open", "labels": [{"name": "backlog"}],
        }
        gh.gql_responses = [
            {"organization": {"projectV2": {"id": "PVT_1"}}},
            {"node": {"fields": {"pageInfo": {"hasNextPage": False}, "nodes": [
                {"id": "F_ST", "name": "Status", "dataType": "SINGLE_SELECT", "options": [{"id": "O_RDY", "name": "Ready"}]},
                {"id": "F_SZ", "name": "Size", "dataType": "SINGLE_SELECT", "options": []},
                {"id": "F_MD", "name": "Model", "dataType": "SINGLE_SELECT", "options": []},
                {"id": "F_FN", "name": "Review Findings", "dataType": "NUMBER"},
                {"id": "F_RN", "name": "Fix Rounds", "dataType": "NUMBER"},
                {"id": "F_KT", "name": "Agent kTokens", "dataType": "NUMBER"},
                {"id": "F_RL", "name": "Release", "dataType": "TEXT"},
            ]}}},
            {"node": {"items": {"pageInfo": {"hasNextPage": False}, "nodes": []}}},
            {"addProjectV2ItemById": {"item": {"id": "PVTI_99"}}},
            {"updateProjectV2ItemFieldValue": {"projectV2Item": {"id": "PVTI_99"}}},
            {"updateProjectV2ItemFieldValue": {"projectV2Item": {"id": "PVTI_99"}}},
            {"clearProjectV2ItemFieldValue": {"projectV2Item": {"id": "PVTI_99"}}},
            {"createProjectV2Field": {"projectV2Field": {"id": "F_NEW"}}},
        ]
        b = GraphqlBoard(gh, _cfg())
        it = b.item(Ref("my-org/app", 99))
        self.assertEqual((it.id, it.number, it.labels), ("PVTI_99", 99, ["backlog"]))
        b.set_fields(it, {"status": "O_RDY", "ktokens": 15, "release": None})
        created = b.create_field({"name": "Turns", "data_type": "number"})
        self.assertEqual(created, {"id": "F_NEW"})
        gql_vars = [c[2] for c in gh.calls if c[0] == "GQL"]
        self.assertEqual(gql_vars[-4]["value"], {"singleSelectOptionId": "O_RDY"})
        self.assertEqual(gql_vars[-3]["value"], {"number": 15})
        self.assertEqual(gql_vars[-2]["fieldId"], "F_RL")
        self.assertEqual(gql_vars[-1]["input"], {"projectId": "PVT_1", "dataType": "NUMBER", "name": "Turns"})

    def test_missing_project_raises_wf_error(self):
        gh = FakeGqlGh()
        gh.gql_responses = [{"organization": {"projectV2": None}}]
        with self.assertRaisesRegex(WfError, "project #7 for my-org not found"):
            GraphqlBoard(gh, _cfg()).fields()


if __name__ == "__main__":
    unittest.main()
