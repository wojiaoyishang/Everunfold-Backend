"""Export the private moderation and workspace contract without touching a database."""

import json
from pathlib import Path
from typing import Any

from app.modules.comments.schemas import OperationsContract


def build_schema() -> dict[str, Any]:
    schema = OperationsContract.model_json_schema()
    schema["$schema"] = "http://json-schema.org/draft-07/schema#"
    schema["x-everunfold-contract-version"] = "1.4.0"
    schema["x-everunfold-operations"] = [
        {
            "name": "readWorkspace",
            "path": "/v1/admin/workspace",
            "method": "GET",
            "response": "workspace",
        },
        {
            "name": "queryWorkspaceAnalytics",
            "path": "/v1/admin/workspace/analytics",
            "method": "POST",
            "input": "workspace_analytics_query",
            "response": "workspace_analytics",
        },
        {
            "name": "saveWorkspaceLayout",
            "path": "/v1/admin/workspace/layout",
            "method": "POST",
            "input": "workspace_layout_input",
            "response": "workspace_layout",
        },
        *[
            {
                "name": name,
                "path": "/v1/admin/comments/" + path,
                "method": "POST",
                "input": key,
                "response": response,
            }
            for name, path, key, response in [
                ("queryComments", "query", "query", "catalog"),
                ("moderateComments", "moderate", "moderate", "result"),
                ("editComment", "edit", "edit", "result"),
                ("replyToComment", "reply", "edit", "result"),
            ]
        ],
    ]
    return schema


if __name__ == "__main__":
    (Path(__file__).resolve().parents[1] / "contracts/operations-v1.schema.json").write_text(
        json.dumps(build_schema(), ensure_ascii=False, indent=2) + "\n",
        encoding="utf-8",
        newline="\n",
    )
