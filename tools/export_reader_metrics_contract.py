"""Export public view metrics and operation metadata without connecting to storage."""

import json
from pathlib import Path

from app.modules.content.reader_metrics_schema import ReaderMetricsContract


def main() -> None:
    schema = ReaderMetricsContract.model_json_schema()
    schema["$schema"] = "http://json-schema.org/draft-07/schema#"
    schema["x-everunfold-contract-version"] = "0.4.0"
    schema["description"] = "Content views and imported moment like counts."
    schema["x-everunfold-operations"] = [
        {
            "name": "readArticleMetrics",
            "path": "/v1/reader/metrics",
            "query": "metrics_query",
            "response": "article_metrics",
        },
        {
            "name": "recordArticleView",
            "path": "/v1/reader/views",
            "method": "POST",
            "input": "article_view_input",
            "response": "article_view",
        },
    ]
    target = Path(__file__).resolve().parents[1] / "contracts" / "reader-metrics-v0.1.schema.json"
    target.write_text(
        json.dumps(schema, ensure_ascii=False, indent=2) + "\n", encoding="utf-8", newline="\n"
    )


if __name__ == "__main__":
    main()
