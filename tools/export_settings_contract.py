"""Export settings types/operations without accessing live configuration or a database."""

import json
from pathlib import Path
from typing import Any

from app.modules.settings.languages import LANGUAGE_REGIONS
from app.modules.settings.schemas import SettingsContract


def build_schema() -> dict[str, Any]:
    schema = SettingsContract.model_json_schema()
    schema["$schema"] = "http://json-schema.org/draft-07/schema#"
    schema["x-everunfold-contract-version"] = "1.69.0"
    schema["x-everunfold-language-regions"] = LANGUAGE_REGIONS
    schema["x-everunfold-operations"] = [
        {
            "name": "saveBackendPlugin",
            "path": "/v1/admin/extensions/backend/{plugin_id}",
            "method": "PATCH",
            "input": "backend_plugin_change",
            "response": "extensions",
        },
        {
            "name": "readActiveBackendPlugins",
            "path": "/v1/admin/extensions/active-backend",
            "method": "GET",
            "response": "active_backend_plugins",
        },
        {
            "name": "openNodeWorkspace",
            "path": "/v1/admin/frontend-nodes/{node_id}/workspace-session",
            "method": "POST",
            "response": "workspace_ticket",
        },
        {
            "name": "readNodeWorkspace",
            "path": "/v1/admin/frontend-nodes/{node_id}/workspace",
            "method": "GET",
            "response": "node_workspace",
        },
        {
            "name": "saveNodeSiteOverrides",
            "path": "/v1/admin/frontend-nodes/{node_id}/site-overrides",
            "method": "PATCH",
            "input": "node_site_overrides",
            "response": "policy",
        },
        {
            "name": "readNodePresence",
            "path": "/v1/admin/frontend-nodes/presence",
            "method": "GET",
            "response": "node_presence",
        },
        {
            "name": "saveNodePlugin",
            "path": "/v1/admin/frontend-nodes/{node_id}/plugins/{plugin_id}",
            "method": "PATCH",
            "input": "node_plugin_change",
            "response": "policy",
        },
        {
            "name": "readCdnSettings",
            "path": "/v1/admin/settings/cdn",
            "method": "GET",
            "response": "cdn_settings",
        },
        {
            "name": "saveCdnSettings",
            "path": "/v1/admin/settings/cdn",
            "method": "PATCH",
            "input": "save_cdn_settings",
            "response": "cdn_settings",
        },
        {
            "name": "readMediaMirrorSettings",
            "path": "/v1/admin/settings/media-mirror",
            "method": "GET",
            "response": "media_mirror_settings",
        },
        {
            "name": "readMediaMirrorConfiguration",
            "path": "/v1/admin/settings/media-mirror",
            "method": "GET",
            "input": "media_mirror_configuration_query",
            "response": "media_mirror_configuration",
        },
        {
            "name": "readMediaMirrorProgress",
            "path": "/v1/admin/frontend-nodes/{node_id}/media-mirror/progress",
            "method": "GET",
            "response": "media_mirror_progress",
        },
        {
            "name": "syncMediaMirror",
            "path": "/v1/admin/frontend-nodes/{node_id}/media-mirror/sync",
            "method": "POST",
            "input": "sync_media_mirror",
            "response": "media_mirror_sync_receipt",
        },
        {
            "name": "startMediaMirrorFullSync",
            "path": "/v1/admin/frontend-nodes/{node_id}/media-mirror/full-sync",
            "method": "POST",
            "input": "start_media_mirror_full_sync",
            "response": "media_mirror_full_sync_receipt",
        },
        {
            "name": "readRequestIPPolicy",
            "path": "/v1/admin/settings/real-ip",
            "method": "GET",
            "response": "request_ip_policy",
        },
        {
            "name": "saveRequestIPPolicy",
            "path": "/v1/admin/settings/real-ip",
            "method": "PATCH",
            "input": "save_request_ip_policy",
            "response": "request_ip_policy",
        },
        {
            "name": "readRequestIPDiagnostic",
            "path": "/v1/admin/settings/real-ip/diagnostics",
            "method": "GET",
            "input": "request_ip_diagnostic_query",
            "response": "request_ip_diagnostic",
        },
        {
            "name": "readPageInjectionSettings",
            "path": "/v1/admin/settings/page-injections",
            "method": "GET",
            "response": "page_injection_state",
        },
        {
            "name": "savePageInjectionSettings",
            "path": "/v1/admin/settings/page-injections",
            "method": "PATCH",
            "input": "save_page_injections",
            "response": "page_injection_state",
        },
        {
            "name": "readAdminPageInjections",
            "path": "/v1/admin/page-injections",
            "method": "GET",
            "response": "page_injection_rules",
        },
        {
            "name": "readAccountPageInjections",
            "path": "/v1/admin/page-injections/account",
            "method": "GET",
            "response": "page_injection_rules",
        },
        {
            "name": "readQueryCacheReport",
            "path": "/v1/admin/frontend-nodes/query-cache",
            "method": "GET",
            "input": "query_cache_report_request",
            "response": "query_cache_report",
        },
        {
            "name": "readNodeCache",
            "path": "/v1/admin/frontend-nodes/{node_id}/cache",
            "method": "GET",
            "response": "cache_node_state",
        },
        {
            "name": "rebuildNodeCache",
            "path": "/v1/admin/frontend-nodes/{node_id}/cache/rebuild",
            "method": "POST",
            "input": "cache_rebuild",
            "response": "cache_rebuild_result",
        },
        {
            "name": "pruneNodeCache",
            "path": "/v1/admin/frontend-nodes/{node_id}/cache/prune",
            "method": "POST",
            "response": "cache_prune_result",
        },
        {
            "name": "clearNodeCache",
            "path": "/v1/admin/frontend-nodes/{node_id}/cache/clear",
            "method": "POST",
            "response": "cache_clear_result",
        },
        {
            "name": "readNodesMonitor",
            "path": "/v1/admin/nodes-monitor",
            "method": "GET",
            "response": "nodes_monitor_state",
        },
        {
            "name": "authorizeLocalNodeOperation",
            "path": "/v1/admin/nodes-monitor/local-proof",
            "method": "POST",
            "input": "nodes_local_proof_request",
            "response": "nodes_local_proof",
        },
        {
            "name": "watchTaskProgress",
            "path": "/v1/admin/tasks/watch",
            "method": "POST",
            "input": "watch_task",
            "response": "task_progress",
        },
        {
            "name": "sendTestMail",
            "path": "/v1/admin/settings/mail/test",
            "method": "POST",
            "input": "test_mail",
            "response": "test_mail_state",
        },
        {
            "name": "readTestMail",
            "path": "/v1/admin/settings/mail/test/status",
            "method": "POST",
            "input": "test_mail_lookup",
            "response": "test_mail_state",
        },
        {
            "name": "readMailSettings",
            "path": "/v1/admin/settings/mail",
            "method": "GET",
            "response": "mail",
        },
        {
            "name": "saveMailSettings",
            "path": "/v1/admin/settings/mail",
            "method": "PATCH",
            "input": "save_mail",
            "response": "mail",
        },
        {
            "name": "readRuntime",
            "path": "/v1/admin/runtime",
            "method": "GET",
            "response": "runtime",
        },
        {
            "name": "controlRuntime",
            "path": "/v1/admin/runtime/control",
            "method": "POST",
            "input": "runtime_command",
            "response": "runtime",
        },
        {
            "name": "queryExtensionUsage",
            "path": "/v1/admin/extensions/usage",
            "method": "POST",
            "input": "extension_usage_query",
            "response": "extension_usage",
        },
        {
            "name": "readExtensions",
            "path": "/v1/admin/extensions",
            "method": "GET",
            "response": "extensions",
        },
        {
            "name": "queryNavigationResources",
            "path": "/v1/admin/settings/navigation-resources",
            "method": "POST",
            "input": "navigation_query",
            "response": "navigation_catalog",
        },
        {
            "name": "readShortcodes",
            "path": "/v1/admin/shortcodes",
            "method": "GET",
            "response": "shortcode_catalog",
        },
        {
            "name": "saveShortcode",
            "path": "/v1/admin/shortcodes/save",
            "method": "POST",
            "input": "save_shortcode",
            "response": "shortcode_item",
        },
        {
            "name": "previewShortcode",
            "path": "/v1/admin/shortcodes/preview",
            "method": "POST",
            "input": "preview_shortcode",
            "response": "shortcode_preview",
        },
        {
            "name": "applyShortcode",
            "path": "/v1/admin/shortcodes/apply",
            "method": "POST",
            "input": "shortcode_action",
            "response": "shortcode_catalog",
        },
        {
            "name": "archiveShortcode",
            "path": "/v1/admin/shortcodes/archive",
            "method": "POST",
            "input": "shortcode_action",
            "response": "shortcode_catalog",
        },
        {
            "name": "restoreShortcode",
            "path": "/v1/admin/shortcodes/restore",
            "method": "POST",
            "input": "restore_shortcode",
            "response": "shortcode_item",
        },
        {
            "name": "queryFonts",
            "path": "/v1/admin/fonts/query",
            "method": "POST",
            "input": "icon_query",
            "response": "fonts",
        },
        {
            "name": "previewMediaRemoval",
            "path": "/v1/admin/media/remove-preview",
            "method": "POST",
            "input": "media_removal_intent",
            "response": "media_removal_preview",
        },
        {
            "name": "removeMedia",
            "path": "/v1/admin/media/remove",
            "method": "POST",
            "input": "media_remove",
            "response": "media_removal",
        },
        {
            "name": "restoreMedia",
            "path": "/v1/admin/media/restore",
            "method": "POST",
            "input": "media_lookup",
            "response": "media_removal",
        },
        {
            "name": "readMedia",
            "path": "/v1/admin/media/detail",
            "method": "POST",
            "input": "media_lookup",
            "response": "media_details",
        },
        {
            "name": "updateMedia",
            "path": "/v1/admin/media/update",
            "method": "POST",
            "input": "media_update",
            "response": "media_details",
        },
        {
            "name": "editMedia",
            "path": "/v1/admin/media/edit",
            "method": "POST",
            "input": "media_edit",
            "response": "media_details",
        },
        {
            "name": "queryMedia",
            "path": "/v1/admin/media/query",
            "method": "POST",
            "input": "media_query",
            "response": "media_catalog",
        },
        {
            "name": "uploadMedia",
            "path": "/v1/admin/media/upload",
            "method": "POST",
            "input": "media_upload",
            "encoding": "binary",
            "response": "media_item",
        },
        {
            "name": "startMediaUpload",
            "path": "/v1/admin/media/upload",
            "method": "POST",
            "input": "media_upload_start",
            "encoding": "binary",
            "response": "media_upload_status",
        },
        {
            "name": "readMediaUpload",
            "path": "/v1/admin/media/upload",
            "method": "GET",
            "input": "upload_status_query",
            "response": "media_upload_status",
        },
        {
            "name": "queryIcons",
            "path": "/v1/admin/icons/query",
            "method": "POST",
            "input": "icon_query",
            "response": "icons",
        },
        {
            "name": "uploadIcon",
            "path": "/v1/admin/icons/upload",
            "method": "POST",
            "input": "icon_upload",
            "response": "icon",
        },
        {
            "name": "readSettings",
            "path": "/v1/admin/settings",
            "method": "GET",
            "response": "settings",
        },
        {
            "name": "saveSettings",
            "path": "/v1/admin/settings",
            "method": "PATCH",
            "input": "save_settings",
            "response": "settings",
        },
        {
            "name": "readDiscussionSettings",
            "path": "/v1/admin/settings/discussion",
            "method": "GET",
            "response": "discussion_settings",
        },
        {
            "name": "saveDiscussionSettings",
            "path": "/v1/admin/settings/discussion",
            "method": "PATCH",
            "input": "save_discussion_settings",
            "response": "discussion_settings",
        },
        {
            "name": "readFrontendNodes",
            "path": "/v1/admin/frontend-nodes",
            "method": "GET",
            "response": "nodes",
        },
        {
            "name": "readCachePolicy",
            "path": "/v1/admin/frontend-nodes/{node_id}/cache-policy",
            "method": "GET",
            "response": "policy",
        },
        {
            "name": "saveCachePolicy",
            "path": "/v1/admin/frontend-nodes/{node_id}/cache-policy",
            "method": "PATCH",
            "input": "save_policy",
            "response": "policy",
        },
        {
            "name": "retrySettingsSync",
            "path": "/v1/admin/frontend-nodes/{node_id}/sync",
            "method": "POST",
            "response": "nodes",
        },
        {
            "name": "readTranslations",
            "path": "/v1/admin/settings/translations",
            "method": "GET",
            "response": "translations",
        },
        {
            "name": "saveTranslations",
            "path": "/v1/admin/settings/translations",
            "method": "PATCH",
            "input": "save_translations",
            "response": "translations",
        },
    ]
    return schema


def main() -> None:
    target = Path(__file__).resolve().parents[1] / "contracts/settings-v1.schema.json"
    target.write_text(
        json.dumps(build_schema(), ensure_ascii=False, indent=2) + "\n",
        encoding="utf-8",
        newline="\n",
    )


if __name__ == "__main__":
    main()
