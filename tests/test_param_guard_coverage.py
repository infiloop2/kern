"""Coverage tests for the outbound parameter guard.

Two jobs:

1. Completeness: every agent-controlled string input field of every bundled
   tool action is classified exactly once - either GUARDED (its call site
   passes it through ``api.outbound.guard_request_parameter_string``) or
   EXEMPT with a recorded reason. Adding a tool or field without classifying
   it here fails the build, which is what keeps the classification honest as
   the tool set grows.

2. Behavior: for each guarded field, driving the real tool code with a
   secret- or identifier-carrying value produces a denial whose descriptive
   message reaches the agent, proving the guard sits on the request path
   rather than beside it.
"""

from __future__ import annotations

import importlib
import pkgutil
import unittest
from unittest.mock import patch

import host.tools
from host.param_guard import PARAM_GUARD_PROTECTION, PARAM_GUARD_TECHNICAL_DETAIL, ParamGuardDenied
from host.tools.results import ActionFailed
from host.tools.shared.inputs import ToolInputValidationError
from test_tools import FakeHostAPI

# (tool_id, action_id, field) -> guarded free-text parameter. The tool's
# package test and the behavioral tests below exercise each.
GUARDED_FIELDS = {
    ("aeo_checker", "check_query", "query"),
    ("trustmrr", "get_startup", "slug"),
    ("trustmrr", "list_startups", "xHandle"),
    ('prolific', 'get_filters', 'search'),
    ('prolific', 'get_eligibility_count', 'filters'),
    ('prolific', 'list_studies', 'search'),
    ('prolific', 'export_demographics', 'filters'),
    ('prolific', 'create_study', 'study'),
    ("browser", "screenshot_url", "url"),
    ("browser", "fetch_rendered_page", "url"),
    *(("instagram_ads", action, "after") for action in (
        "list_accounts", "list_identities", "list_posts", "lookup_targeting",
        "list_campaigns", "get_campaign", "get_performance",
    )),
    ("instagram_ads", "lookup_targeting", "query"),
    ("instagram_ads", "diagnose_account", "pages_after"),
    ("instagram_ads", "diagnose_account", "instagram_after"),
    ("instagram_ads", "diagnose_account", "user_pages_after"),
    ("x_ads", "list_accounts", "cursor"),
    ("x_ads", "list_funding_sources", "cursor"),
    ("x_ads", "list_promotable_users", "cursor"),
    ("x_ads", "list_posts", "cursor"),
    ("x_ads", "lookup_targeting", "cursor"),
    ("x_ads", "lookup_targeting", "query"),
    ("x_ads", "list_campaigns", "cursor"),
    ("x_ads", "get_campaign", "cursor"),
    ("x_ads", "find_audience_reports", "cursor"),
    ("indexnow", "submit_urls", "urls"),
    ("seo_metrics_api", "get_keyword_metrics", "keywords"),
    ("ahrefs_domain_rating", "get_domain_rating", "domain"),
    ("openrouter", "create_heygen_video", "prompt"),
    ("instagram", "get_recent_media", "after"),
    ("instagram", "get_comments", "after"),
    ("instagram", "get_comment_replies", "after"),
    ("instagram", "get_conversations", "after"),
    ("instagram", "get_messages", "after"),
    ("instagram", "get_messages", "conversation_id"),
    ("cloudwatch_logs", "filter_log_events", "request_id"),
    ("cloudwatch_logs", "filter_log_events", "search_text"),
    ("cloudwatch_logs", "filter_log_events", "next_token"),

    ("elevenlabs", "list_voices", "search"),
    ("elevenlabs", "list_voices", "next_page_token"),
    ("elevenlabs", "design_voice", "voice_description"),
    ("elevenlabs", "design_voice", "text"),
    ("elevenlabs", "save_voice", "name"),
    ("elevenlabs", "save_voice", "voice_description"),
    ("elevenlabs", "generate_speech", "text"),
    ("elevenlabs", "generate_music", "prompt"),
    ("elevenlabs", "generate_music", "sections"),
    ("elevenlabs", "generate_sound_effect", "text"),

    ("reddit_scrapecreators", "search_posts", "query"),
    ("reddit_scrapecreators", "search_posts", "subreddit"),
    ("reddit_scrapecreators", "search_posts", "cursor"),
    ("reddit_scrapecreators", "get_subreddit_posts", "subreddit"),
    ("reddit_scrapecreators", "get_subreddit_posts", "cursor"),
    ("reddit_scrapecreators", "read_comments", "cursor"),

    ("apify_developer", "search_store", "query"),
    ("apify_developer", "run_actor", "input_json"),
    ('tradingview', 'get_watchlist', 'watchlist_id'),
    ('tradingview', 'get_ohlcv', 'symbol'),
    ('tradingview', 'get_ohlcv', 'interval'),
    ('tradingview', 'get_ohlcv', 'date_from'),
    ('tradingview', 'get_ohlcv', 'date_to'),
    ('tradingview', 'get_ohlcv', 'format'),
    ('tradingview', 'get_economic_data', 'symbol'),
    ('tradingview', 'get_economic_data', 'date_from'),
    ('tradingview', 'get_economic_data', 'date_to'),
    ('tradingview', 'get_economic_symbols', 'country'),
    ('tradingview', 'get_economic_symbols', 'category'),
    ('tradingview', 'get_economic_symbols', 'search'),
    ('tradingview', 'search_symbols', 'query'),
    ('tradingview', 'search_symbols', 'type_filter'),
    ('tradingview', 'get_symbol_data', 'symbol'),
    ('tradingview', 'get_symbol_data', 'columns'),
    ('tradingview', 'run_screener', 'market'),
    ('tradingview', 'run_screener', 'filters'),
    ('tradingview', 'run_screener', 'sort_by'),
    ('tradingview', 'run_screener', 'sort_order'),
    ('tradingview', 'run_screener', 'columns'),
    ('tradingview', 'run_screener', 'symbol_types'),
    ('tradingview', 'run_screener', 'filter_preset'),
    ('tradingview', 'run_screener', 'symbolset'),
    ('tradingview', 'get_symbol_data_batch', 'symbols'),
    ('tradingview', 'get_symbol_data_batch', 'columns'),
    ('tradingview', 'get_screener_columns', 'market'),
    ('tradingview', 'get_screener_columns', 'group'),
    ('tradingview', 'get_screener_columns', 'search'),
    ('tradingview', 'get_technicals_rating', 'symbol'),
    ('tradingview', 'get_technicals_rating', 'interval'),
    ('tradingview', 'get_news', 'symbol'),
    ('tradingview', 'get_news', 'lang'),
    ('tradingview', 'get_news_story', 'id'),
    ('tradingview', 'get_news_story', 'lang'),
    ('tradingview', 'get_documents', 'symbol'),
    ('tradingview', 'get_documents', 'category'),
    ('tradingview', 'get_documents', 'event'),
    ('tradingview', 'get_documents', 'start_date'),
    ('tradingview', 'get_documents', 'end_date'),
    ('tradingview', 'get_document_view', 'view_id'),
    ('tradingview', 'get_economic_calendar', 'countries'),
    ('tradingview', 'get_economic_calendar', 'currencies'),
    ('tradingview', 'get_economic_calendar', 'category'),
    ('tradingview', 'get_economic_calendar', 'date_from'),
    ('tradingview', 'get_economic_calendar', 'date_to'),
    ('tradingview', 'list_alerts', 'symbol'),
    ('tradingview', 'get_alerts_log', 'symbol'),
    ('tradingview', 'search_pine_scripts', 'query'),
    ('tradingview', 'search_pine_scripts', 'scope'),
    ('tradingview', 'search_pine_scripts', 'kind'),
    ('tradingview', 'get_pine_script_info', 'code'),
    ('tradingview', 'get_pine_script_info', 'script_id'),
    ('tradingview', 'get_pine_script_info', 'version'),
    ('tradingview', 'get_pine_script_source', 'script_id'),
    ('tradingview', 'get_pine_script_source', 'version'),
    ('tradingview', 'validate_pine_script', 'code'),
    ('tradingview', 'run_pine_indicator', 'code'),
    ('tradingview', 'run_pine_indicator', 'script_id'),
    ('tradingview', 'run_pine_indicator', 'version'),
    ('tradingview', 'run_pine_indicator', 'inputs'),
    ('tradingview', 'run_pine_indicator', 'symbol'),
    ('tradingview', 'run_pine_indicator', 'timeframe'),
    ('tradingview', 'run_pine_indicator', 'format'),
    ('tradingview', 'run_pine_backtest', 'code'),
    ('tradingview', 'run_pine_backtest', 'script_id'),
    ('tradingview', 'run_pine_backtest', 'version'),
    ('tradingview', 'run_pine_backtest', 'inputs'),
    ('tradingview', 'run_pine_backtest', 'symbol'),
    ('tradingview', 'run_pine_backtest', 'timeframe'),
    ('tradingview', 'run_pine_backtest', 'date_from'),
    ('tradingview', 'run_pine_backtest', 'date_to'),
    ("upwork", "get_account", "org_uid"),
    ("upwork", "get_account", "profile_key"),
    ("upwork", "get_account", "limit"),
    ("upwork", "get_account", "cursor"),
    ("upwork", "search_jobs", "org_uid"),
    ("upwork", "search_jobs", "query"),
    ("upwork", "search_jobs", "title"),
    ("upwork", "search_jobs", "job_type"),
    ("upwork", "search_jobs", "experience_level"),
    ("upwork", "search_jobs", "budget_min"),
    ("upwork", "search_jobs", "budget_max"),
    ("upwork", "search_jobs", "rate_min"),
    ("upwork", "search_jobs", "rate_max"),
    ("upwork", "search_jobs", "skills"),
    ("upwork", "search_jobs", "sort"),
    ("upwork", "search_jobs", "limit"),
    ("upwork", "search_jobs", "cursor"),
    ("upwork", "get_job", "org_uid"),
    ("upwork", "get_job", "job_id"),
    ("upwork", "get_recommended_jobs", "org_uid"),
    ("upwork", "get_recommended_jobs", "mode"),
    ("upwork", "get_recommended_jobs", "days_posted"),
    ("upwork", "get_recommended_jobs", "from_date"),
    ("upwork", "get_recommended_jobs", "to_date"),
    ("upwork", "get_recommended_jobs", "limit"),
    ("upwork", "get_recommended_jobs", "cursor"),
    ("upwork", "list_proposals", "org_uid"),
    ("upwork", "list_proposals", "status"),
    ("upwork", "list_proposals", "limit"),
    ("upwork", "list_proposals", "cursor"),
    ("upwork", "get_proposal", "org_uid"),
    ("upwork", "get_proposal", "proposal_id"),
    ("upwork", "list_invitations", "org_uid"),
    ("upwork", "list_invitations", "job_posting_id"),
    ("upwork", "list_invitations", "status"),
    ("upwork", "list_invitations", "limit"),
    ("upwork", "list_invitations", "cursor"),
    ("upwork", "list_conversations", "org_uid"),
    ("upwork", "list_conversations", "room_type"),
    ("upwork", "list_conversations", "limit"),
    ("upwork", "list_conversations", "cursor"),
    ("upwork", "read_messages", "org_uid"),
    ("upwork", "read_messages", "room_id"),
    ("upwork", "read_messages", "limit"),
    ("upwork", "read_messages", "cursor"),
    ("vercel_analytics", "query_visits", "path"),
    ("vercel_analytics", "list_projects", "cursor"),
    ("apify", "search_businesses", "location"),
    ("apify", "search_businesses", "query"),
    ("brave_search", "search_web", "query"),
    ("google_docs", "search_documents", "query"),
    ("google_docs", "search_documents", "page_token"),
    ("google_docs", "read_document", "document_id"),
    ("google_docs", "edit_document", "document_id"),
    ("gmail", "search_messages", "query"),
    ("gmail", "read_message", "message_id"),
    ("gmail", "read_thread", "thread_id"),
    ("gmail", "list_drafts", "page_token"),
    ("gmail", "list_drafts", "query"),
    ("google_search_console", "inspect_url", "inspection_url"),
    ("google_search_console", "inspect_urls", "urls"),
    ("google_search_console", "query_search_analytics", "dimension_filters"),
    ("fal_ai", "generate_video", "prompt"),
    ("instagram_discovery", "search_reels", "query"),
    ("instagram_discovery", "search_hashtag", "hashtag"),
    ("instagram_discovery", "get_reels_by_audio", "cursor"),
    ("google_search", "search", "query"),
    ("openai_images", "generate_image", "prompt"),
    ("polymarket", "search", "query"),
    ("polymarket", "get_market", "slug"),
    ("pagespeed_insights", "analyze_page", "url"),
    ("runway", "generate_video", "prompt"),
    ("runway", "generate_video", "negative_prompt"),
    ("runway", "edit_video", "prompt"),
    ("runway", "generate_image", "prompt"),
    ("runway", "generate_speech", "text"),
    ("reddit", "get_subreddit_posts", "subreddit"),
    ("reddit", "search_posts", "query"),
    ("reddit", "search_posts", "subreddit"),
    ("twitter", "search_tweets", "query"),
    ("web_fetch", "fetch_page", "url"),
    ("web_fetch", "fetch_page_file", "url"),
    ("web_fetch", "download_media", "url"),
    ("web_fetch", "head_url", "url"),
    ("twitterapi_io", "search_tweets", "query"),
    ("twitterapi_io", "search_tweets", "exclude_usernames"),
    ("zoho_mail", "search_messages", "search_key"),
    ("zoho_mail", "create_folder", "name"),
}

# (tool_id, action_id, field) -> reason it is deliberately not guarded.
# Every entry is exact: wildcards would let a newly added action or field
# inherit an exemption without an explicit audit decision.
APPROVAL_GATED = "approval-gated content: the operator approval is the control"
TYPED = "typed value: enum/id/timestamp/cursor grammar is stricter than scanning"

EXEMPT_FIELDS = {
    ("browser", "screenshot_url", "full_scroll"): "Strict boolean selects a local capture mode.",
    ("aeo_checker", "check_query", "provider"): TYPED,
    ("nse_filings", "lookup_company", "ticker"): TYPED,
    ("nse_filings", "list_filings", "ticker"): TYPED,
    ("nse_filings", "list_filings", "category"): TYPED,
    ("nse_filings", "list_filings", "date_from"): TYPED,
    ("nse_filings", "list_filings", "date_to"): TYPED,
    ("nse_filings", "list_filings", "page"): TYPED,
    ("nse_filings", "download_document", "ticker"): TYPED,
    ("nse_filings", "download_document", "category"): TYPED,
    ("nse_filings", "download_document", "date_from"): TYPED,
    ("nse_filings", "download_document", "date_to"): TYPED,
    ("nse_filings", "download_document", "page"): TYPED,
    ("nse_filings", "download_document", "document"): "Safe basename requires fresh issuer-index membership on the fixed NSE archive host.",
    ("sec_edgar", "lookup_company", "ticker"): "Matched locally against a fixed SEC directory; never sent in the request.",
    ("sec_edgar", "get_submissions", "cik"): TYPED,
    ("sec_edgar", "get_submissions", "history_file"): "Strict CIK-bound submissions filename grammar.",
    ("sec_edgar", "get_company_facts", "cik"): TYPED,
    ("sec_edgar", "list_filing_documents", "cik"): TYPED,
    ("sec_edgar", "list_filing_documents", "accession"): TYPED,
    ("sec_edgar", "download_document", "cik"): TYPED,
    ("sec_edgar", "download_document", "accession"): TYPED,
    ("sec_edgar", "download_document", "document"): "Validated basename must match an independently fetched SEC directory before it is sent.",
    **{("trustmrr", "list_startups", field): TYPED for field in (
        "page", "limit", "sort", "onSale", "category", "teamSize", "fundingStatus",
        "minRevenue", "maxRevenue", "minMrr", "maxMrr", "minGrowth", "maxGrowth", "minPrice", "maxPrice",
    )},
    ("aurora_postgres", "query", "sql"): "Private storage in the operator-configured database; content scanning is intentionally disabled.",
    ("aurora_postgres", "query", "params"): "Private storage in the operator-configured database; content scanning is intentionally disabled.",
    ("aurora_postgres", "insert_rows", "rows"): "Private storage in the operator-configured database; content scanning is intentionally disabled.",
    ("aurora_postgres", "describe_table", "table"): TYPED,
    ("aurora_postgres", "query", "limit"): TYPED,
    ("aurora_postgres", "insert_rows", "table"): TYPED,
    ("aurora_postgres", "insert_rows", "columns"): TYPED,
    ("aurora_postgres", "insert_rows", "on_conflict"): TYPED,
    ("aurora_postgres", "manage_schema", "operation"): TYPED,
    ("aurora_postgres", "manage_schema", "table"): TYPED,
    ("aurora_postgres", "manage_schema", "columns"): TYPED,
    ("aurora_postgres", "manage_schema", "primary_key"): TYPED,
    ("aurora_postgres", "manage_schema", "partition_by"): TYPED,
    ("aurora_postgres", "manage_schema", "column"): TYPED,
    ("aurora_postgres", "manage_schema", "name"): TYPED,
    ("aurora_postgres", "manage_schema", "unique"): TYPED,
    ("aurora_postgres", "manage_schema", "partition"): TYPED,
    ("aurora_postgres", "manage_schema", "from"): TYPED,
    ("aurora_postgres", "manage_schema", "to"): TYPED,
    ("aurora_postgres", "drop_table", "table"): APPROVAL_GATED,
    ("aurora_postgres", "manage_schema", "references_table"): TYPED,
    ("aurora_postgres", "manage_schema", "references_columns"): TYPED,
    ("aurora_postgres", "manage_schema", "check"): "Private storage in the operator-configured database; content scanning is intentionally disabled.",
    ("aurora_postgres", "delete_row", "table"): TYPED,
    ("aurora_postgres", "delete_row", "key"): "Private storage in the operator-configured database; content scanning is intentionally disabled.",
    ("aurora_postgres", "update_row", "table"): TYPED,
    ("aurora_postgres", "update_row", "key"): "Private storage in the operator-configured database; content scanning is intentionally disabled.",
    ("aurora_postgres", "update_row", "set"): "Private storage in the operator-configured database; content scanning is intentionally disabled.",
    ("aurora_postgres", "drop_column", "table"): APPROVAL_GATED,
    ("aurora_postgres", "drop_column", "column"): APPROVAL_GATED,
    ("aurora_postgres", "drop_index", "table"): APPROVAL_GATED,
    ("aurora_postgres", "drop_index", "name"): APPROVAL_GATED,
    ("aurora_postgres", "drop_constraint", "table"): APPROVAL_GATED,
    ("aurora_postgres", "drop_constraint", "constraint"): APPROVAL_GATED,
    ("aurora_postgres", "drop_constraint", "not_null_column"): APPROVAL_GATED,
    ('prolific', 'get_filters', 'limit'): TYPED,
    ('prolific', 'get_filters', 'workspace_id'): TYPED,
    ('prolific', 'get_eligibility_count', 'workspace_id'): TYPED,
    ('prolific', 'get_eligibility_count', 'study_type'): TYPED,
    ('prolific', 'list_studies', 'state'): TYPED,
    ('prolific', 'list_studies', 'page'): TYPED,
    ('prolific', 'list_studies', 'page_size'): TYPED,
    ('prolific', 'get_study', 'study_id'): TYPED,
    ('prolific', 'list_submissions', 'study_id'): TYPED,
    ('prolific', 'list_submissions', 'limit'): TYPED,
    ('prolific', 'list_submissions', 'offset'): TYPED,
    ('prolific', 'export_demographics', 'study_id'): TYPED,
    ('prolific', 'list_collections', 'workspace_id'): TYPED,
    ('prolific', 'list_collections', 'limit'): TYPED,
    ('prolific', 'list_collections', 'offset'): TYPED,
    ('prolific', 'get_collection', 'collection_id'): TYPED,
    ('prolific', 'export_collection', 'collection_id'): TYPED,
    ('prolific', 'get_collection_export_status', 'collection_id'): TYPED,
    ('prolific', 'get_collection_export_status', 'export_id'): TYPED,
    ('prolific', 'save_collection', 'collection_id'): APPROVAL_GATED,
    ('prolific', 'save_collection', 'collection'): APPROVAL_GATED,
    ('prolific', 'save_collection_export', 'collection_id'): TYPED,
    ('prolific', 'save_collection_export', 'export_id'): TYPED,
    ('prolific', 'start_study', 'study_id'): APPROVAL_GATED,
    ('prolific', 'halt_study', 'study_id'): APPROVAL_GATED,
    ('prolific', 'approve_submissions', 'submission_ids'): APPROVAL_GATED,
    **{("instagram_ads", action, field): TYPED for action, fields in (
        ("list_accounts", ("limit",)),
        ("get_account", ("account_id",)),
        ("diagnose_account", ("account_id", "limit")),
        ("list_identities", ("account_id", "limit")),
        ("list_posts", ("account_id", "page_id", "instagram_user_id", "limit")),
        ("lookup_targeting", ("account_id", "type", "limit")),
        ("list_campaigns", ("account_id", "limit")),
        ("get_campaign", ("account_id", "campaign_id", "limit")),
        ("get_performance", ("account_id", "campaign_id", "start_date", "end_date", "limit")),
    ) for field in fields},
    **{("instagram_ads", "launch_campaign", field): APPROVAL_GATED for field in (
        "account_id", "page_id", "instagram_user_id", "media_id", "name", "objective",
        "special_ad_category", "lifetime_budget", "start_time", "end_time", "audience",
        "destination_url",
    )},
    **{("instagram_ads", "end_campaign", field): APPROVAL_GATED for field in ("account_id", "campaign_id")},
    ("x_ads", "list_accounts", "count"): TYPED,
    ("x_ads", "get_account", "account_id"): TYPED,
    ("x_ads", "list_funding_sources", "account_id"): TYPED,
    ("x_ads", "list_funding_sources", "count"): TYPED,
    ("x_ads", "list_promotable_users", "account_id"): TYPED,
    ("x_ads", "list_promotable_users", "count"): TYPED,
    ("x_ads", "list_posts", "account_id"): TYPED,
    ("x_ads", "list_posts", "count"): TYPED,
    ("x_ads", "list_posts", "promotable_user_id"): TYPED,
    ("x_ads", "lookup_targeting", "count"): TYPED,
    ("x_ads", "lookup_targeting", "kind"): TYPED,
    ("x_ads", "lookup_targeting", "location_type"): TYPED,
    ("x_ads", "lookup_targeting", "country_code"): TYPED,
    ("x_ads", "list_campaigns", "account_id"): TYPED,
    ("x_ads", "list_campaigns", "count"): TYPED,
    ("x_ads", "get_campaign", "account_id"): TYPED,
    ("x_ads", "get_campaign", "count"): TYPED,
    ("x_ads", "get_campaign", "campaign_id"): TYPED,
    ("x_ads", "get_ad_group", "account_id"): TYPED,
    ("x_ads", "get_ad_group", "line_item_id"): TYPED,
    ("x_ads", "get_performance", "account_id"): TYPED,
    ("x_ads", "get_performance", "campaign_id"): TYPED,
    ("x_ads", "get_performance", "line_item_id"): TYPED,
    ("x_ads", "get_performance", "promoted_post_id"): TYPED,
    ("x_ads", "find_audience_reports", "count"): TYPED,
    ("x_ads", "get_performance", "start_time"): TYPED,
    ("x_ads", "get_performance", "end_time"): TYPED,
    **{("x_ads", action, field): TYPED
       for action in ("get_reach", "start_audience_report", "get_audience_report", "find_audience_reports")
       for field in ("account_id", "campaign_id", "start_time", "end_time")},
    **{("x_ads", action, field): TYPED
       for action in ("start_audience_report", "get_audience_report", "find_audience_reports")
       for field in ("country", "segmentation_type")},
    ("x_ads", "get_audience_report", "job_id"): TYPED,
    ("x_ads", "get_audience_report", "offset"): TYPED,
    **{("x_ads", "launch_campaign", key): TYPED for key in (
        "account_id", "funding_instrument_id", "promotable_user_id", "post_id", "daily_budget_amount_local_micro",
        "total_budget_amount_local_micro", "start_time", "end_time", "objective", "audience_expansion",
    )},
    ("x_ads", "launch_campaign", "name"): APPROVAL_GATED,
    ("x_ads", "launch_campaign", "targeting"): APPROVAL_GATED,
    ("x_ads", "end_campaign", "account_id"): TYPED,
    ("x_ads", "end_campaign", "campaign_id"): TYPED,
    ("seo_metrics_api", "get_keyword_metrics", "country"): "Exactly two ASCII letters, normalized uppercase.",
    ("ahrefs_domain_rating", "get_domain_rating", "version"): TYPED,
    ("openrouter", "create_heygen_video", "mode"): TYPED,
    **{("openrouter", "create_heygen_video", key): TYPED for key in ("image_asset_id", "reference_image_asset_ids", "reference_video_asset_ids", "reference_audio_asset_ids")},
    ("openrouter", "create_heygen_video", "duration_seconds"): TYPED,
    ("openrouter", "create_heygen_video", "resolution"): TYPED,
    ("openrouter", "create_heygen_video", "aspect_ratio"): TYPED,
    ("openrouter", "create_heygen_video", "seed"): TYPED,
    ("openrouter", "get_task", "task_id"): TYPED,
    ("openrouter", "save_video", "task_id"): TYPED,
    ("browser", "x_post_tweet", "text"): APPROVAL_GATED,
    ("browser", "x_post_tweet", "account_id"): "Stable local browser profile lookup; not sent to a website.",
    ("browser", "x_post_tweet", "in_reply_to_tweet_id"): TYPED,
    ("browser", "linkedin_read_conversation", "account_id"): "Exact acct_ grammar and saved LinkedIn lookup; the ID is local and never sent to LinkedIn.",
    ("browser", "linkedin_read_conversation", "recipient_profile_url"): "Closed HTTPS LinkedIn /in/ URL grammar; no arbitrary host, path, query, credentials or fragment.",
    ("browser", "linkedin_send_dm", "account_id"): "Exact acct_ grammar and saved LinkedIn lookup, bound by approval; never sent to LinkedIn.",
    ("browser", "linkedin_send_dm", "recipient_profile_url"): "Closed HTTPS LinkedIn /in/ URL grammar, resolved to and approval-bound with a verified member identity.",
    ("browser", "linkedin_send_dm", "text"): APPROVAL_GATED,
    ("fal_ai", "generate_video", "image_asset_id"): TYPED,
    ("fal_ai", "generate_video", "end_image_asset_id"): TYPED,
    ("fal_ai", "generate_video", "reference_image_asset_ids"): TYPED,
    ("fal_ai", "generate_video", "reference_video_asset_ids"): TYPED,
    ("fal_ai", "generate_video", "reference_audio_asset_ids"): TYPED,
    ("runway", "generate_video", "prompt_images"): TYPED,
    ("runway", "generate_video", "reference_images"): TYPED,
    ("runway", "generate_video", "reference_videos"): TYPED,
    ("runway", "generate_video", "reference_audio"): TYPED,
    ("runway", "edit_video", "keyframes"): TYPED,
    ("fal_ai", "upscale_image", "image_asset_id"): TYPED,
    ("fal_ai", "upscale_image", "model"): TYPED,
    ("fal_ai", "upscale_image", "upscale_factor"): TYPED,
    ("fal_ai", "upscale_image", "output_format"): TYPED,
    ("fal_ai", "upscale_image", "face_enhancement"): TYPED,
    ("fal_ai", "upscale_image", "sharpen"): TYPED,
    ("fal_ai", "upscale_image", "denoise"): TYPED,
    ("fal_ai", "upscale_image", "fix_compression"): TYPED,
    ("fal_ai", "upscale_video", "video_asset_id"): TYPED,
    ("fal_ai", "upscale_video", "model"): TYPED,
    ("fal_ai", "upscale_video", "upscale_factor"): TYPED,
    ("fal_ai", "upscale_video", "target_fps"): TYPED,
    ("fal_ai", "upscale_video", "compression"): TYPED,
    ("fal_ai", "upscale_video", "noise"): TYPED,
    ("fal_ai", "upscale_video", "halo"): TYPED,
    ("fal_ai", "upscale_video", "grain"): TYPED,
    ("fal_ai", "upscale_video", "recover_detail"): TYPED,
    ("fal_ai", "upscale_video", "softness"): TYPED,
    ("fal_ai", "upscale_video", "h264_output"): TYPED,
    ("fal_ai", "get_task", "task_id"): TYPED,
    ("fal_ai", "save_image", "task_id"): TYPED,
    ("fal_ai", "save_video", "task_id"): TYPED,
    ("runway", "upscale_image", "source_width"): TYPED,
    ("runway", "upscale_image", "source_height"): TYPED,
    ("runway", "upscale_video", "estimated_output_frames"): TYPED,
    ("runway", "upscale_image", "image_asset_id"): TYPED,
    ("runway", "upscale_image", "scale_factor"): TYPED,
    ("runway", "upscale_image", "flavor"): TYPED,
    ("runway", "upscale_image", "sharpen"): TYPED,
    ("runway", "upscale_image", "smart_grain"): TYPED,
    ("runway", "upscale_image", "ultra_detail"): TYPED,
    ("runway", "upscale_video", "video_asset_id"): TYPED,
    ("runway", "upscale_video", "resolution"): TYPED,
    ("runway", "upscale_video", "flavor"): TYPED,
    ("runway", "upscale_video", "creativity"): TYPED,
    ("runway", "upscale_video", "fps_boost"): TYPED,
    ("runway", "upscale_video", "sharpen"): TYPED,
    ("runway", "upscale_video", "smart_grain"): TYPED,
    ("runway", "save_image", "task_id"): TYPED,
    ("cloudwatch_logs", "filter_log_events", "log_group"): TYPED,
    ("cloudwatch_logs", "filter_log_events", "start_time"): TYPED,
    ("cloudwatch_logs", "filter_log_events", "end_time"): TYPED,
    ("cloudwatch_logs", "filter_log_events", "limit"): TYPED,
    ("cloudwatch_logs", "filter_log_events", "order"): TYPED,

    ("elevenlabs", "list_voices", "page_size"): TYPED,
    ("elevenlabs", "design_voice", "model"): TYPED,
    ("elevenlabs", "design_voice", "should_enhance"): TYPED,
    ("elevenlabs", "preview_voice", "generated_voice_id"): TYPED,
    ("elevenlabs", "save_voice", "generated_voice_id"): TYPED,
    ("elevenlabs", "generate_speech", "voice_id"): TYPED,
    ("elevenlabs", "generate_speech", "model"): TYPED,
    ("elevenlabs", "generate_speech", "stability"): TYPED,
    ("elevenlabs", "generate_speech", "style"): TYPED,
    ("elevenlabs", "generate_speech", "speed"): TYPED,
    ("elevenlabs", "generate_speech", "similarity_boost"): TYPED,
    ("elevenlabs", "generate_music", "duration_ms"): TYPED,
    ("elevenlabs", "generate_music", "force_instrumental"): TYPED,
    ("elevenlabs", "generate_sound_effect", "duration_seconds"): TYPED,
    ("elevenlabs", "generate_sound_effect", "loop"): TYPED,
    ("elevenlabs", "generate_sound_effect", "prompt_influence"): TYPED,

    ("reddit_scrapecreators", "search_posts", "sort"): TYPED,
    ("reddit_scrapecreators", "search_posts", "timeframe"): TYPED,
    ("reddit_scrapecreators", "search_posts", "limit"): TYPED,
    ("reddit_scrapecreators", "get_subreddit_posts", "sort"): TYPED,
    ("reddit_scrapecreators", "get_subreddit_posts", "timeframe"): TYPED,
    ("reddit_scrapecreators", "get_subreddit_posts", "limit"): TYPED,
    ("reddit_scrapecreators", "read_post", "post_id"): TYPED,
    ("reddit_scrapecreators", "read_comments", "post_id"): TYPED,
    ("reddit_scrapecreators", "read_comments", "limit"): TYPED,

    ("upwork", "list_conversations", "unread_only"): TYPED,
    ("upwork", "search_jobs", "verified_payment_only"): TYPED,
    ("apify_developer", "search_store", "limit"): TYPED,
    ("apify_developer", "search_store", "offset"): TYPED,
    ("apify_developer", "search_store", "sort"): TYPED,
    ("apify_developer", "list_actors", "limit"): TYPED,
    ("apify_developer", "list_actors", "offset"): TYPED,
    ("apify_developer", "get_actor", "actor_id"): TYPED,
    ("apify_developer", "get_monetization", "actor_id"): TYPED,
    ("apify_developer", "set_monetization", "actor_id"): APPROVAL_GATED,
    ("apify_developer", "set_monetization", "minimum_run_budget_usd"): APPROVAL_GATED,
    ("apify_developer", "set_monetization", "events"): APPROVAL_GATED,
    ("apify_developer", "list_builds", "actor_id"): TYPED,
    ("apify_developer", "list_builds", "limit"): TYPED,
    ("apify_developer", "list_builds", "offset"): TYPED,
    ("apify_developer", "get_build", "build_id"): TYPED,
    ("apify_developer", "list_runs", "actor_id"): TYPED,
    ("apify_developer", "list_runs", "limit"): TYPED,
    ("apify_developer", "list_runs", "offset"): TYPED,
    ("apify_developer", "get_run", "run_id"): TYPED,
    ("apify_developer", "read_log", "job_id"): TYPED,
    ("apify_developer", "read_log", "kind"): TYPED,
    ("apify_developer", "export_results", "run_id"): TYPED,
    ("apify_developer", "export_results", "limit"): TYPED,
    ("apify_developer", "export_results", "offset"): TYPED,
    ("apify_developer", "create_actor", "name"): APPROVAL_GATED,
    ("apify_developer", "create_actor", "title"): APPROVAL_GATED,
    ("apify_developer", "create_actor", "description"): APPROVAL_GATED,
    ("apify_developer", "create_version", "actor_id"): APPROVAL_GATED,
    ("apify_developer", "create_version", "version"): APPROVAL_GATED,
    ("apify_developer", "create_version", "files"): APPROVAL_GATED,
    ("apify_developer", "build_actor", "actor_id"): APPROVAL_GATED,
    ("apify_developer", "build_actor", "version"): APPROVAL_GATED,
    ("apify_developer", "run_actor", "build_id"): TYPED,
    ("apify_developer", "run_actor", "timeout_seconds"): TYPED,
    ("apify_developer", "run_actor", "memory_mb"): TYPED,
    ("apify_developer", "run_actor", "max_charge_usd"): TYPED,
    ("apify_developer", "publish_actor", "actor_id"): APPROVAL_GATED,
    ("apify_developer", "set_latest_build", "actor_id"): APPROVAL_GATED,
    ("apify_developer", "set_latest_build", "build_id"): APPROVAL_GATED,
    ("apify_developer", "set_latest_build", "test_run_id"): APPROVAL_GATED,
    ("apify_developer", "publish_actor", "build_id"): APPROVAL_GATED,
    ("apify_developer", "publish_actor", "test_run_id"): APPROVAL_GATED,
    ("apify_developer", "publish_actor", "title"): APPROVAL_GATED,
    ("apify_developer", "publish_actor", "description"): APPROVAL_GATED,
    ("apify_developer", "publish_actor", "categories"): APPROVAL_GATED,
    ('tradingview', 'create_watchlist', 'name'): APPROVAL_GATED,
    ('tradingview', 'create_watchlist', 'symbols'): APPROVAL_GATED,
    ('tradingview', 'delete_watchlist', 'watchlist_id'): APPROVAL_GATED,
    ('tradingview', 'add_to_watchlist', 'watchlist_id'): APPROVAL_GATED,
    ('tradingview', 'add_to_watchlist', 'symbols'): APPROVAL_GATED,
    ('tradingview', 'remove_from_watchlist', 'watchlist_id'): APPROVAL_GATED,
    ('tradingview', 'remove_from_watchlist', 'symbols'): APPROVAL_GATED,
    ('tradingview', 'update_watchlist', 'watchlist_id'): APPROVAL_GATED,
    ('tradingview', 'update_watchlist', 'name'): APPROVAL_GATED,
    ('tradingview', 'update_watchlist', 'description'): APPROVAL_GATED,
    ('tradingview', 'get_ohlcv', 'count'): TYPED,
    ('tradingview', 'get_ohlcv', 'summary'): TYPED,
    ('tradingview', 'run_screener', 'limit'): TYPED,
    ('tradingview', 'get_news', 'limit'): TYPED,
    ('tradingview', 'get_news', 'offset'): TYPED,
    ('tradingview', 'get_documents', 'limit'): TYPED,
    ('tradingview', 'get_economic_calendar', 'min_importance'): TYPED,
    ('tradingview', 'create_alert', 'symbol'): APPROVAL_GATED,
    ('tradingview', 'create_alert', 'conditions'): APPROVAL_GATED,
    ('tradingview', 'create_alert', 'price'): APPROVAL_GATED,
    ('tradingview', 'create_alert', 'condition'): APPROVAL_GATED,
    ('tradingview', 'create_alert', 'message'): APPROVAL_GATED,
    ('tradingview', 'create_alert', 'name'): APPROVAL_GATED,
    ('tradingview', 'create_alert', 'resolution'): APPROVAL_GATED,
    ('tradingview', 'create_alert', 'expiration'): APPROVAL_GATED,
    ('tradingview', 'create_alert', 'auto_deactivate'): APPROVAL_GATED,
    ('tradingview', 'create_alert', 'email'): APPROVAL_GATED,
    ('tradingview', 'create_alert', 'mobile_push'): APPROVAL_GATED,
    ('tradingview', 'create_alert', 'popup'): APPROVAL_GATED,
    ('tradingview', 'update_alert', 'alert_id'): APPROVAL_GATED,
    ('tradingview', 'update_alert', 'message'): APPROVAL_GATED,
    ('tradingview', 'update_alert', 'name'): APPROVAL_GATED,
    ('tradingview', 'update_alert', 'expiration'): APPROVAL_GATED,
    ('tradingview', 'update_alert', 'auto_deactivate'): APPROVAL_GATED,
    ('tradingview', 'update_alert', 'email'): APPROVAL_GATED,
    ('tradingview', 'update_alert', 'mobile_push'): APPROVAL_GATED,
    ('tradingview', 'update_alert', 'popup'): APPROVAL_GATED,
    ('tradingview', 'delete_alert', 'alert_ids'): APPROVAL_GATED,
    ('tradingview', 'stop_alerts', 'alert_ids'): APPROVAL_GATED,
    ('tradingview', 'restart_alerts', 'alert_ids'): APPROVAL_GATED,
    ('tradingview', 'list_alerts', 'active'): TYPED,
    ('tradingview', 'get_alerts', 'alert_ids'): TYPED,
    ('tradingview', 'get_alerts_log', 'days'): TYPED,
    ('tradingview', 'get_alerts_log', 'limit'): TYPED,
    ('tradingview', 'search_pine_scripts', 'limit'): TYPED,
    ('tradingview', 'create_pine_script', 'code'): APPROVAL_GATED,
    ('tradingview', 'create_pine_script', 'name'): APPROVAL_GATED,
    ('tradingview', 'update_pine_script', 'script_id'): APPROVAL_GATED,
    ('tradingview', 'update_pine_script', 'code'): APPROVAL_GATED,
    ('tradingview', 'run_pine_indicator', 'calc_bars_count'): TYPED,
    ('tradingview', 'run_pine_indicator', 'return_bars'): TYPED,
    ('tradingview', 'run_pine_backtest', 'include_trades'): TYPED,
    ('tradingview', 'run_pine_backtest', 'include_raw'): TYPED,
    ("upwork", "submit_proposal", "org_uid"): APPROVAL_GATED,
    ("upwork", "submit_proposal", "job_reference"): APPROVAL_GATED,
    ("upwork", "submit_proposal", "cover_letter"): APPROVAL_GATED,
    ("upwork", "submit_proposal", "charged_amount"): APPROVAL_GATED,
    ("upwork", "submit_proposal", "estimated_duration"): APPROVAL_GATED,
    ("upwork", "submit_proposal", "payment_mode"): APPROVAL_GATED,
    ("upwork", "submit_proposal", "milestones"): APPROVAL_GATED,
    ("upwork", "submit_proposal", "answers"): APPROVAL_GATED,
    ("upwork", "submit_proposal", "boost_connects"): APPROVAL_GATED,
    ("upwork", "submit_proposal", "team_org_id"): APPROVAL_GATED,
    ("upwork", "submit_proposal", "attachments"): APPROVAL_GATED,
    ("upwork", "submit_proposal", "certificate_ids"): APPROVAL_GATED,
    ("upwork", "submit_proposal", "portfolio_project_ids"): APPROVAL_GATED,
    ("upwork", "send_message", "org_uid"): APPROVAL_GATED,
    ("upwork", "send_message", "room_id"): APPROVAL_GATED,
    ("upwork", "send_message", "message"): APPROVAL_GATED,
    ("upwork", "get_account", "section"): TYPED,
    ("vercel_analytics", "query_visits", "project_id"): TYPED,
    ("vercel_analytics", "query_visits", "start_date"): TYPED,
    ("vercel_analytics", "query_visits", "end_date"): TYPED,
    ("vercel_analytics", "query_visits", "group_by"): TYPED,
    ("vercel_analytics", "query_visits", "limit"): TYPED,
    ("vercel_analytics", "query_visits", "team_id"): TYPED,
    ("vercel_analytics", "list_projects", "team_id"): TYPED,
    ("vercel_analytics", "list_teams", "cursor"): TYPED,

    ("pagespeed_insights", "analyze_page", "strategy"): TYPED,
    ("pagespeed_insights", "analyze_page", "categories"): TYPED,

    ("apify", "search_businesses", "limit"): TYPED,
    ("apify", "search_businesses", "language"): TYPED,
    ("apify", "search_businesses", "minimum_rating"): TYPED,
    ("apify", "search_businesses", "website_filter"): TYPED,
    ("apify", "search_businesses", "skip_closed"): TYPED,
    ("apify", "get_business_details", "place_id"): TYPED,
    ("apify", "get_business_details", "language"): TYPED,
    ("apify", "get_business_details", "max_reviews"): TYPED,
    ("apify", "get_business_details", "max_images"): TYPED,
    ("google_docs", "create_document", "requests"): APPROVAL_GATED,
    ("google_docs", "create_document", "title"): APPROVAL_GATED,
    ("google_docs", "read_document", "view"): TYPED,
    ("google_docs", "search_documents", "search_in"): TYPED,
    ("google_docs", "read_document", "offset"): TYPED,
    ("google_docs", "read_document", "revision_id"): TYPED,
    ("google_docs", "edit_document", "revision_id"): APPROVAL_GATED,
    ("google_docs", "edit_document", "requests"): APPROVAL_GATED,
    ("gmail", "search_messages", "start_time"): TYPED,
    ("gmail", "search_messages", "end_time"): TYPED,
    ("gmail", "list_drafts", "include_spam_trash"): TYPED,
    ("gmail", "send_email", "to"): APPROVAL_GATED,
    ("gmail", "send_email", "subject"): APPROVAL_GATED,
    ("gmail", "send_email", "blocks"): APPROVAL_GATED,
    ("gmail", "message_action", "action"): TYPED,
    ("gmail", "message_action", "message_ids"): APPROVAL_GATED,
    ("gmail", "message_action", "label_ids"): APPROVAL_GATED,
    ("gmail", "label_action", "action"): TYPED,
    ("gmail", "label_action", "label_id"): APPROVAL_GATED,
    ("gmail", "label_action", "name"): APPROVAL_GATED,
    ("gmail", "label_action", "background_color"): TYPED,
    ("gmail", "label_action", "text_color"): TYPED,
    ("gmail", "draft_action", "action"): TYPED,
    ("gmail", "draft_action", "draft_id"): APPROVAL_GATED,
    ("gmail", "draft_action", "to"): APPROVAL_GATED,
    ("gmail", "draft_action", "subject"): APPROVAL_GATED,
    ("gmail", "draft_action", "blocks"): APPROVAL_GATED,
    ("google_calendar", "read_events", "start_time"): TYPED,
    ("google_calendar", "read_events", "end_time"): TYPED,
    ("google_calendar", "event_change", "operation"): TYPED,
    ("google_calendar", "event_change", "event_id"): TYPED,
    ("google_calendar", "event_change", "start_time"): TYPED,
    ("google_calendar", "event_change", "end_time"): TYPED,
    ("google_calendar", "event_change", "summary"): APPROVAL_GATED,
    ("google_calendar", "event_change", "description"): APPROVAL_GATED,
    ("google_calendar", "event_change", "location"): APPROVAL_GATED,
    ("google_calendar", "event_change", "time_zone"): APPROVAL_GATED,
    ("google_search_console", "query_search_analytics", "site_url"): TYPED,
    ("google_search_console", "query_search_analytics", "start_date"): TYPED,
    ("google_search_console", "query_search_analytics", "end_date"): TYPED,
    ("google_search_console", "query_search_analytics", "dimensions"): TYPED,
    ("google_search_console", "query_search_analytics", "search_type"): TYPED,
    ("google_search_console", "query_search_analytics", "aggregation_type"): TYPED,
    ("google_search_console", "query_search_analytics", "data_state"): TYPED,
    ("google_search_console", "query_search_analytics", "row_limit"): TYPED,
    ("google_search_console", "query_search_analytics", "start_row"): TYPED,
    ("google_search_console", "list_sitemaps", "site_url"): TYPED,
    ("google_search_console", "inspect_url", "site_url"): TYPED,
    ("google_search_console", "inspect_urls", "site_url"): TYPED,
    ("google_search_console", "inspect_urls", "language_code"): TYPED,
    ("google_search_console", "inspect_url", "language_code"): TYPED,
    ("google_search_console", "submit_sitemap", "site_url"): TYPED,
    ("google_search_console", "submit_sitemap", "sitemap_url"): APPROVAL_GATED,
    ("fal_ai", "generate_video", "resolution"): TYPED,
    ("fal_ai", "generate_video", "aspect_ratio"): TYPED,
    ("fal_ai", "generate_video", "duration_seconds"): TYPED,
    ("fal_ai", "generate_video", "prompt_expansion_mode"): TYPED,
    ("fal_ai", "generate_video", "seed"): TYPED,
    ("ibkr", "get_positions", "account_id"): TYPED,
    ("ibkr", "get_account_summary", "account_id"): TYPED,
    ("ibkr", "get_trades", "account_id"): TYPED,
    ("ibkr", "get_trades", "days"): TYPED,
    ("instagram", "get_recent_media", "limit"): TYPED,
    ("instagram", "get_audience_insights", "metric"): TYPED,
    ("instagram", "get_audience_insights", "breakdown"): TYPED,
    ("instagram", "get_audience_insights", "timeframe"): TYPED,
    ("instagram", "get_reel_insights", "media_id"): TYPED,
    ("instagram", "get_comments", "media_id"): TYPED,
    ("instagram", "get_comments", "limit"): TYPED,
    ("instagram", "get_comment_replies", "comment_id"): TYPED,
    ("instagram", "get_comment_replies", "limit"): TYPED,
    ("instagram", "get_conversations", "limit"): TYPED,
    ("instagram", "get_messages", "limit"): TYPED,
    ("instagram", "reply_to_comment", "comment_id"): APPROVAL_GATED,
    ("instagram", "reply_to_comment", "text"): APPROVAL_GATED,
    ("instagram", "reply_to_conversation", "conversation_id"): APPROVAL_GATED,
    ("instagram", "reply_to_conversation", "text"): APPROVAL_GATED,
    ("instagram", "post_image", "image_asset_id"): TYPED,
    ("instagram", "post_image", "caption"): APPROVAL_GATED,
    ("instagram", "post_carousel", "image_asset_ids"): TYPED,
    ("instagram", "post_carousel", "caption"): APPROVAL_GATED,
    ("instagram", "post_reel", "video_asset_id"): TYPED,
    ("instagram", "post_reel", "caption"): APPROVAL_GATED,
    ("instagram", "post_reel", "share_to_feed"): TYPED,
    ("instagram_discovery", "search_reels", "page"): TYPED,
    ("instagram_discovery", "search_reels", "date_posted"): TYPED,
    ("instagram_discovery", "search_reels", "limit"): TYPED,
    ("instagram_discovery", "search_hashtag", "reels_only"): TYPED,
    ("instagram_discovery", "search_hashtag", "date_posted"): TYPED,
    ("instagram_discovery", "search_hashtag", "cursor"): TYPED,
    ("instagram_discovery", "search_hashtag", "limit"): TYPED,
    ("instagram_discovery", "get_trending_reels", "limit"): TYPED,
    ("instagram_discovery", "get_reels_by_audio", "audio_id"): TYPED,
    ("instagram_discovery", "get_reels_by_audio", "limit"): TYPED,
    ("instagram_discovery", "get_reel_details", "url"): TYPED,
    ("google_search", "search", "page"): TYPED,
    ("google_search", "search", "limit"): TYPED,
    ("google_search", "search", "country"): TYPED,
    ("google_search", "search", "language"): TYPED,
    ("linkedin", "create_post", "text"): APPROVAL_GATED,
    ("linkedin", "create_post", "visibility"): TYPED,
    ("polymarket", "search", "limit_per_type"): TYPED,
    ("polymarket", "get_market", "market_id"): TYPED,
    ("polymarket", "list_markets", "limit"): TYPED,
    ("polymarket", "list_markets", "offset"): TYPED,
    ("polymarket", "list_markets", "order"): TYPED,
    ("polymarket", "list_markets", "include_closed"): TYPED,
    ("polymarket", "list_events", "limit"): TYPED,
    ("polymarket", "list_events", "offset"): TYPED,
    ("polymarket", "list_events", "order"): TYPED,
    ("polymarket", "list_events", "include_closed"): TYPED,
    ("polymarket", "get_order_book", "token_id"): TYPED,
    ("polymarket", "price_history", "token_id"): TYPED,
    ("polymarket", "price_history", "interval"): TYPED,
    ("reddit", "get_home_feed", "sort"): TYPED,
    ("reddit", "get_home_feed", "time_filter"): TYPED,
    ("reddit", "get_home_feed", "limit"): TYPED,
    ("reddit", "get_home_feed", "after"): TYPED,
    ("reddit", "get_subreddit_posts", "sort"): TYPED,
    ("reddit", "get_subreddit_posts", "time_filter"): TYPED,
    ("reddit", "get_subreddit_posts", "limit"): TYPED,
    ("reddit", "get_subreddit_posts", "after"): TYPED,
    ("reddit", "search_posts", "sort"): TYPED,
    ("reddit", "search_posts", "time_filter"): TYPED,
    ("reddit", "search_posts", "limit"): TYPED,
    ("reddit", "search_posts", "after"): TYPED,
    ("reddit", "read_post", "post_id"): TYPED,
    ("reddit", "read_post", "comment_sort"): TYPED,
    ("reddit", "read_post", "comment_limit"): TYPED,
    ("reddit", "create_post", "subreddit"): APPROVAL_GATED,
    ("reddit", "create_post", "title"): APPROVAL_GATED,
    ("reddit", "create_post", "kind"): TYPED,
    ("reddit", "create_post", "text"): APPROVAL_GATED,
    ("reddit", "create_post", "url"): APPROVAL_GATED,
    ("reddit", "create_comment", "parent_id"): APPROVAL_GATED,
    ("reddit", "create_comment", "text"): APPROVAL_GATED,
    ("openai_images", "generate_image", "model"): TYPED,
    ("openai_images", "generate_image", "size"): TYPED,
    ("openai_images", "generate_image", "quality"): TYPED,
    ("openai_images", "generate_image", "output_format"): TYPED,
    ("openai_images", "generate_image", "image_asset_ids"): TYPED,
    ("runway", "generate_video", "model"): TYPED,
    ("runway", "generate_video", "image_asset_id"): TYPED,
    ("runway", "generate_video", "ratio"): TYPED,
    ("runway", "generate_video", "duration_seconds"): TYPED,
    ("runway", "generate_video", "seed"): TYPED,
    ("runway", "generate_video", "video_asset_id"): TYPED,
    ("runway", "generate_video", "resolution"): TYPED,
    ("runway", "generate_video", "prompt_expansion_mode"): TYPED,
    ("runway", "generate_video", "audio"): TYPED,
    ("runway", "generate_video", "mode"): TYPED,
    ("runway", "generate_video", "output_format"): TYPED,
    ("runway", "generate_video", "prores_profile"): TYPED,
    ("runway", "generate_video", "public_figure_threshold"): TYPED,
    ("runway", "edit_video", "video_asset_id"): TYPED,
    ("runway", "edit_video", "seed"): TYPED,
    ("runway", "edit_video", "ratio"): TYPED,
    ("runway", "edit_video", "target_aspect_ratio"): TYPED,
    ("runway", "edit_video", "output_format"): TYPED,
    ("runway", "edit_video", "prores_profile"): TYPED,
    ("runway", "edit_video", "public_figure_threshold"): TYPED,
    ("runway", "generate_image", "model"): TYPED,
    ("runway", "generate_image", "ratio"): TYPED,
    ("runway", "generate_image", "quality"): TYPED,
    ("runway", "generate_speech", "voice"): TYPED,
    ("runway", "generate_speech", "model"): TYPED,
    ("runway", "generate_speech", "stability"): TYPED,
    ("runway", "generate_speech", "style"): TYPED,
    ("runway", "generate_speech", "speed"): TYPED,
    ("runway", "get_task", "task_id"): TYPED,
    ("runway", "get_task", "output_kind"): TYPED,
    ("runway", "save_video", "task_id"): TYPED,
    ("runway", "save_audio", "task_id"): TYPED,
    ("twitter", "search_tweets", "max_results"): TYPED,
    ("twitter", "search_tweets", "start_time"): TYPED,
    ("twitter", "search_tweets", "since_id"): TYPED,
    ("twitter", "read_tweet", "tweet_id"): TYPED,
    ("twitter", "user_tweets", "username"): TYPED,
    ("twitter", "user_tweets", "user_id"): TYPED,
    ("twitter", "user_tweets", "max_results"): TYPED,
    ("twitter", "get_trends", "woeid"): TYPED,
    ("twitter", "get_trends", "max_trends"): TYPED,
    ("twitter", "lookup_user", "username"): TYPED,
    ("twitter", "lookup_user", "user_id"): TYPED,
    ("twitter", "post_tweet", "text"): APPROVAL_GATED,
    ("twitter", "post_tweet", "in_reply_to_tweet_id"): TYPED,
    ("twitter", "post_tweet", "quote_tweet_id"): TYPED,
    ("twitter", "post_tweet", "video_asset_id"): "Opaque tool-scoped local asset lookup; only the approved video bytes reach X.",
    ("twitter", "post_tweet", "image_asset_ids"): "Opaque tool-scoped local asset lookup; only the approved, hash-verified image bytes reach X.",
    ("twitter", "list_dm_events", "max_results"): TYPED,
    ("twitter", "list_dm_events", "pagination_token"): "Bounded base32hex provider cursor grammar; no free-form query.",
    ("twitter", "read_dm_conversation", "max_results"): TYPED,
    ("twitter", "read_dm_conversation", "pagination_token"): "Bounded base32hex provider cursor grammar; no free-form query.",
    ("twitter", "read_dm_conversation", "recipient_user_id"): TYPED,
    ("twitter", "read_dm_conversation", "dm_conversation_id"): "One 15–19 digit conversation id or two 1–19 digit user ids joined by a hyphen.",
    ("twitter", "send_dm", "recipient_user_id"): TYPED,
    ("twitter", "send_dm", "dm_conversation_id"): "One 15–19 digit conversation id or two 1–19 digit user ids joined by a hyphen; exact approval-bound target.",
    ("twitter", "send_dm", "text"): APPROVAL_GATED,
    ("whatsapp", "list_chats", "limit"): TYPED,
    ("whatsapp", "read_messages", "chat_id"): TYPED,
    ("whatsapp", "read_messages", "limit"): TYPED,
    ("whatsapp", "send_message", "recipient"): TYPED,
    ("whatsapp", "send_message", "text"): APPROVAL_GATED,
    ("whatsapp", "send_message", "media_asset_id"): "Opaque WhatsApp-scoped local asset lookup with ownership/expiry checks; only the approved, hash-verified media bytes reach WhatsApp.",
    ("twitterapi_io", "search_tweets", "query_type"): TYPED,
    ("twitterapi_io", "search_tweets", "max_results"): TYPED,
    ("twitterapi_io", "search_tweets", "lookback_hours"): TYPED,
    ("twitterapi_io", "search_tweets", "since_time"): TYPED,
    ("twitterapi_io", "search_tweets", "until_time"): TYPED,
    ("twitterapi_io", "search_tweets", "exclude_replies"): TYPED,
    ("twitterapi_io", "search_tweets", "exclude_retweets"): TYPED,
    ("zoho_mail", "search_messages", "start"): TYPED,
    ("zoho_mail", "search_messages", "limit"): TYPED,
    ("zoho_mail", "list_messages", "folder_id"): TYPED,
    ("zoho_mail", "list_messages", "start"): TYPED,
    ("zoho_mail", "list_messages", "limit"): TYPED,
    ("zoho_mail", "read_message", "folder_id"): TYPED,
    ("zoho_mail", "read_message", "message_id"): TYPED,
    ("zoho_mail", "download_attachment", "folder_id"): TYPED,
    ("zoho_mail", "download_attachment", "message_id"): TYPED,
    ("zoho_mail", "download_attachment", "attachment_id"): TYPED,
    ("zoho_mail", "create_folder", "parent_folder_id"): TYPED,
    ("zoho_mail", "move_messages", "message_ids"): TYPED,
    ("zoho_mail", "move_messages", "destination_folder_id"): TYPED,
    ("zoho_mail", "move_messages", "source_folder_id"): TYPED,
    ("zoho_mail", "move_messages", "include_archived"): TYPED,
    ("zoho_mail", "archive_messages", "message_ids"): TYPED,
    ("zoho_mail", "send_email", "from_address"): TYPED,
    ("zoho_mail", "send_email", "to"): TYPED,
    ("zoho_mail", "send_email", "cc"): TYPED,
    ("zoho_mail", "send_email", "bcc"): TYPED,
    ("zoho_mail", "send_email", "subject"): APPROVAL_GATED,
    ("zoho_mail", "send_email", "mail_format"): TYPED,
    ("zoho_mail", "send_email", "blocks"): APPROVAL_GATED,
    ("zoho_mail", "send_email", "reply_to"): TYPED,
    ("zoho_mail", "send_email", "attachment_asset_ids"): "tool-scoped staged ids; verified metadata and bytes are bound to operator approval",

    # Country filters stay local; API reads are typed and writes bind exact approval.
    ("google_ads", "list_locations", "query"): "local-only bounded country-name filter; never included in an outbound request",
    ("google_ads", "list_locations", "country_code"): TYPED,
    ("google_ads", "list_locations", "limit"): TYPED,
    ("google_ads", "list_campaigns", "customer_id"): TYPED,
    ("google_ads", "list_campaigns", "limit"): TYPED,
    ("google_ads", "list_ad_groups", "customer_id"): TYPED,
    ("google_ads", "list_ad_groups", "campaign_id"): TYPED,
    ("google_ads", "list_ad_groups", "limit"): TYPED,
    ("google_ads", "report", "customer_id"): TYPED,
    ("google_ads", "report", "report_type"): TYPED,
    ("google_ads", "report", "start_date"): TYPED,
    ("google_ads", "report", "end_date"): TYPED,
    ("google_ads", "report", "campaign_id"): TYPED,
    ("google_ads", "report", "limit"): TYPED,
    ("google_ads", "launch_campaign", "customer_id"): APPROVAL_GATED,
    ("google_ads", "launch_campaign", "name"): APPROVAL_GATED,
    ("google_ads", "launch_campaign", "total_budget_micros"): APPROVAL_GATED,
    ("google_ads", "launch_campaign", "start_time"): APPROVAL_GATED,
    ("google_ads", "launch_campaign", "end_time"): APPROVAL_GATED,
    ("google_ads", "launch_campaign", "geo_target_ids"): APPROVAL_GATED,
    ("google_ads", "launch_campaign", "keywords"): APPROVAL_GATED,
    ("google_ads", "launch_campaign", "final_url"): APPROVAL_GATED,
    ("google_ads", "launch_campaign", "headlines"): APPROVAL_GATED,
    ("google_ads", "launch_campaign", "descriptions"): APPROVAL_GATED,
    ("google_ads", "end_campaign", "customer_id"): APPROVAL_GATED,
    ("google_ads", "end_campaign", "campaign_id"): APPROVAL_GATED,
}

# Tools whose Integration Guide must carry the shared parameter-guard line.
GUARDED_TOOL_IDS = sorted({tool_id for tool_id, _, _ in GUARDED_FIELDS})


def _bundled_manifests():
    for module_info in pkgutil.iter_modules(host.tools.__path__):
        if not module_info.ispkg:
            continue
        module = importlib.import_module(f"host.tools.{module_info.name}")
        tool = getattr(module, "BUNDLED_TOOL", None)
        if tool is not None:
            yield tool.manifest


def _classified(tool_id: str, action_id: str, field: str) -> bool:
    key = (tool_id, action_id, field)
    return key in GUARDED_FIELDS or key in EXEMPT_FIELDS


class CompletenessTest(unittest.TestCase):
    def test_every_action_input_field_is_classified(self) -> None:
        unclassified = []
        seen_fields = set()
        for manifest in _bundled_manifests():
            for action in manifest.actions:
                properties = action.input_schema.get("properties")
                if not isinstance(properties, dict):
                    continue
                for field in properties:
                    seen_fields.add((manifest.tool_id, action.id, field))
                    if not _classified(manifest.tool_id, action.id, field):
                        unclassified.append((manifest.tool_id, action.id, field))
        self.assertEqual(
            unclassified,
            [],
            "Classify each field as GUARDED (and add the guard call plus a "
            "behavioral test) or EXEMPT with a reason.",
        )
        # The guarded set must not retain a stale tool, action, or field.
        self.assertEqual(
            GUARDED_FIELDS - seen_fields,
            set(),
            "Every guarded field must exist in a bundled action schema.",
        )
        self.assertEqual(
            set(EXEMPT_FIELDS) - seen_fields,
            set(),
            "Every exemption must name one current action field exactly.",
        )

    def test_no_field_is_both_guarded_and_exempt(self) -> None:
        self.assertEqual(GUARDED_FIELDS & set(EXEMPT_FIELDS), set())

    def test_exemptions_are_exact_and_approval_exemptions_are_operator_gated(self) -> None:
        actions = {
            (manifest.tool_id, action.id): action
            for manifest in _bundled_manifests()
            for action in manifest.actions
        }
        for (tool_id, action_id, field), reason in EXEMPT_FIELDS.items():
            self.assertNotIn("*", (tool_id, action_id, field))
            if reason == APPROVAL_GATED:
                self.assertEqual(
                    actions[(tool_id, action_id)].approval,
                    "operator",
                    f"{tool_id}.{action_id}.{field} is exempt only while operator-gated",
                )

    def test_guarded_tools_declare_the_shared_guide_protection(self) -> None:
        for manifest in _bundled_manifests():
            if manifest.tool_id in GUARDED_TOOL_IDS:
                self.assertIn(PARAM_GUARD_PROTECTION, manifest.protections)
                self.assertIn(
                    PARAM_GUARD_TECHNICAL_DETAIL,
                    manifest.technical_details,
                    f"{manifest.tool_id} guide must carry the expanded description",
                )
            else:
                self.assertNotIn(PARAM_GUARD_PROTECTION, manifest.protections)
                self.assertNotIn(PARAM_GUARD_TECHNICAL_DETAIL, manifest.technical_details)


class BehavioralDenialTest(unittest.TestCase):
    """Each guarded surface, driven with a value the guard must deny; the
    denial message must reach the caller so the agent can retry."""

    def assert_denied(self, result, fragment: str) -> None:
        self.assertIsInstance(result, ActionFailed)
        self.assertIn(fragment, result.error)
        self.assertIn("retry", result.error)

    def test_ahrefs_domain_denied_before_provider_request(self) -> None:
        from host.tools import ahrefs_domain_rating

        with patch.object(ahrefs_domain_rating, "json_request") as request:
            result = ahrefs_domain_rating.BUNDLED_TOOL.execute(
                "get_domain_rating", {"domain": "AKIAIOSFODNN7EXAMPLE.com"},
                FakeHostAPI(config={"AHREFS_API_KEY": "k"}),
            )
        self.assert_denied(result, "credential")
        request.assert_not_called()

    def test_trustmrr_slug_and_founder_handle_denied_before_provider_request(self) -> None:
        from host.tools import trustmrr

        with patch.object(trustmrr, "_request_bytes_and_headers") as request:
            for action, field in (("get_startup", "slug"), ("list_startups", "xHandle")):
                result = trustmrr.BUNDLED_TOOL.execute(
                    action, {field: "AKIAIOSFODNN7EXAMPLE"},
                    FakeHostAPI(config={"TRUSTMRR_API_KEY": "k"}),
                )
                self.assert_denied(result, "credential")
        request.assert_not_called()

    def test_openrouter_prompt_denied_before_provider_request(self) -> None:
        from host.tools import openrouter

        api = FakeHostAPI(config={"OPENROUTER_API_KEY": "k"})
        with patch.object(openrouter, "json_request") as request:
            result = openrouter.BUNDLED_TOOL.execute("create_heygen_video", {"prompt": "my password is hunter2secret"}, api)
        self.assert_denied(result, "password")
        request.assert_not_called()

    def test_apify_query_and_location_denied(self) -> None:
        from host.tools.apify import BUNDLED_TOOL

        api = FakeHostAPI(config={"APIFY_API_TOKEN": "k"})
        result = BUNDLED_TOOL.execute(
            "search_businesses",
            {"query": "bakery AKIAIOSFODNN7EXAMPLE", "location": "London"},
            api,
        )
        self.assert_denied(result, "credential")
        result = BUNDLED_TOOL.execute(
            "search_businesses",
            {"query": "bakery", "location": "near code 482913"},
            api,
        )
        self.assert_denied(result, "code")

    def test_brave_search_query_denied(self) -> None:
        from host.tools.brave_search import BUNDLED_TOOL

        result = BUNDLED_TOOL.execute(
            "search_web", {"query": "verify AKIAIOSFODNN7EXAMPLE now"}, FakeHostAPI()
        )
        self.assert_denied(result, "credential")

    def test_instagram_paging_cursor_denied(self) -> None:
        from host.tools import instagram
        from test_tools_instagram import connected_api

        result = instagram.BUNDLED_TOOL.execute(
            "get_recent_media", {"after": "AKIAIOSFODNN7EXAMPLE"}, connected_api()
        )
        self.assert_denied(result, "credential")

    def test_instagram_interaction_cursors_and_conversation_id_denied_before_provider_request(self) -> None:
        from host.tools import instagram
        from test_tools_instagram import connected_api
        for action, tool_input in (
            ("get_comments", {"media_id": "123", "after": "AKIAIOSFODNN7EXAMPLE"}),
            ("get_comment_replies", {"comment_id": "456", "after": "AKIAIOSFODNN7EXAMPLE"}),
            ("get_conversations", {"after": "AKIAIOSFODNN7EXAMPLE"}),
            ("get_messages", {"conversation_id": "t_123", "after": "AKIAIOSFODNN7EXAMPLE"}),
            ("get_messages", {"conversation_id": "AKIAIOSFODNN7EXAMPLE"}),
        ):
            with self.subTest(action=action, tool_input=tool_input), patch.object(instagram, "json_request") as request:
                result = instagram.BUNDLED_TOOL.execute(action, tool_input, connected_api())
                self.assert_denied(result, "credential")
                request.assert_not_called()

    def test_search_console_inspection_url_denied(self) -> None:
        from host.tools import google_search_console
        from test_tools_google_search_console import connected_api

        with patch.object(
            google_search_console,
            "_properties",
            return_value=[{"site_url": "https://example.com/", "permission_level": "siteOwner"}],
        ):
            result = google_search_console.BUNDLED_TOOL.execute(
                "inspect_url",
                {
                    "site_url": "https://example.com/",
                    "inspection_url": "https://example.com/?token=AKIAIOSFODNN7EXAMPLE",
                },
                connected_api(),
            )
        self.assert_denied(result, "credential")

    def test_browser_screenshot_url_denied_before_capture(self) -> None:
        from host.tools.browser import BUNDLED_TOOL

        for url in ("https://example.com/?token=AKIAIOSFODNN7EXAMPLE",
                    "https://example.com/#token=AKIAIOSFODNN7EXAMPLE"):
            with self.subTest(url=url), patch("host.tools.browser.screenshot.client.screenshot") as capture:
                result = BUNDLED_TOOL.execute("screenshot_url", {"url": url}, FakeHostAPI())
                self.assert_denied(result, "credential")
                capture.assert_not_called()
                self.assert_denied(BUNDLED_TOOL.execute("fetch_rendered_page", {"url": url}, FakeHostAPI()), "credential")

    def test_web_fetch_url_denied(self) -> None:
        from host.tools.web_fetch import BUNDLED_TOOL

        for action in ("fetch_page", "fetch_page_file", "download_media", "head_url"):
            result = BUNDLED_TOOL.execute(
                action,
                {"url": "https://example.com/lookup?q=AKIAIOSFODNN7EXAMPLE"},
                FakeHostAPI(),
            )
            self.assert_denied(result, "credential")

    def test_zoho_mail_search_query_denied(self) -> None:
        from host.tools.zoho_mail import BUNDLED_TOOL
        from test_tools_zoho_mail import connected_api

        result = BUNDLED_TOOL.execute(
            "search_messages",
            {"search_key": "entire:AKIAIOSFODNN7EXAMPLE"},
            connected_api(),
        )
        self.assert_denied(result, "credential")

    def test_zoho_mail_folder_name_denied_before_provider_call(self) -> None:
        from host.tools import zoho_mail
        from test_tools_zoho_mail import connected_api

        with patch.object(zoho_mail, "json_request") as request:
            result = zoho_mail.BUNDLED_TOOL.execute(
                "create_folder",
                {"name": "AKIAIOSFODNN7EXAMPLE"},
                connected_api(),
            )
        self.assert_denied(result, "credential")
        request.assert_not_called()

    def test_gmail_page_token_denied(self) -> None:
        from host.tools import gmail

        with self.assertRaises(ParamGuardDenied):
            gmail._draft_list_parameters(
                {"page_token": "AKIAIOSFODNN7EXAMPLE"}, FakeHostAPI()
            )

    def test_gmail_direct_read_ids_are_guarded_as_machine_tokens(self) -> None:
        from host.tools import gmail

        api = FakeHostAPI()
        self.assertEqual(
            gmail._direct_provider_token(
                {"message_id": "abcdef1234567890"}, "message_id", api
            ),
            "abcdef1234567890",
        )
        with self.assertRaises(ParamGuardDenied):
            gmail._direct_provider_token(
                {"thread_id": "AKIAIOSFODNN7EXAMPLE"}, "thread_id", api
            )

    def test_polymarket_search_and_slug_denied(self) -> None:
        from host.tools.polymarket import BUNDLED_TOOL

        result = BUNDLED_TOOL.execute(
            "search", {"query": "will alice@example.com win"}, FakeHostAPI()
        )
        self.assert_denied(result, "email address")
        result = BUNDLED_TOOL.execute(
            "get_market", {"slug": "market-482913488123"}, FakeHostAPI()
        )
        self.assert_denied(result, "digits")

    def test_instagram_discovery_query_and_hashtag_denied(self) -> None:
        from host.tools.instagram_discovery import BUNDLED_TOOL

        api = FakeHostAPI(config={"SCRAPECREATORS_API_KEY": "k"})
        result = BUNDLED_TOOL.execute(
            "search_reels", {"query": "code 482913 reels"}, api
        )
        self.assert_denied(result, "code")
        result = BUNDLED_TOOL.execute("search_hashtag", {"hashtag": "sale4829134881234"}, api)
        self.assert_denied(result, "digits")
        result = BUNDLED_TOOL.execute(
            "get_reels_by_audio",
            {"audio_id": "1392969992841787", "cursor": "AKIAIOSFODNN7EXAMPLE"},
            api,
        )
        self.assert_denied(result, "credential")

    def test_google_search_query_denied(self) -> None:
        from host.tools.google_search import BUNDLED_TOOL

        api = FakeHostAPI(config={"SERPERAPI_API_KEY": "k"})
        result = BUNDLED_TOOL.execute(
            "search", {"query": "posts by alice.smith@acme.com"}, api
        )
        self.assert_denied(result, "email address")

    def test_openai_images_prompt_denied(self) -> None:
        from host.tools.openai_images import BUNDLED_TOOL

        api = FakeHostAPI(config={"OPENAI_API_KEY": "sk-test"})
        result = BUNDLED_TOOL.execute(
            "generate_image", {"prompt": "poster reading ssn 219-09-9999"}, api
        )
        self.assert_denied(result, "Social Security number")

    def test_runway_prompt_and_speech_denied(self) -> None:
        from host.tools import runway

        with self.assertRaises(ParamGuardDenied):
            runway._image_request(FakeHostAPI(), {"prompt": "ssn 219-09-9999 poster"})
        with self.assertRaises(ParamGuardDenied):
            runway._speech_request(FakeHostAPI(), {"text": "my password is hunter2secret"})

    def test_runway_external_urls_are_rejected(self) -> None:
        from host.tools import runway

        api = FakeHostAPI()
        # Even a clean public URL is rejected; source media must be staged.
        clean = "https://images.example.com/cat.jpg"
        with self.assertRaises(ToolInputValidationError):
            runway.options.media_uri({"uri": clean}, "image", api, {})
        # A secret/identifier encoded into the URL is denied.
        with self.assertRaises(ToolInputValidationError):
            runway.options.media_uri(
                {"uri": "https://x.example.com/c?d=alice@example.com"}, "image", api, {}
            )


    def test_h3max_prompt_and_every_reference_url_are_denied(self) -> None:
        from host.tools.fal_ai import h3max

        api = FakeHostAPI()
        with self.assertRaises(ParamGuardDenied):
            h3max._generation_request(api, {"prompt": "ssn 219-09-9999 poster"})
        for field in (
            "image_url",
            "end_image_url",
            "reference_image_urls",
            "reference_video_urls",
            "reference_audio_urls",
        ):
            with self.subTest(field=field), self.assertRaises(ToolInputValidationError):
                if field == "end_image_url":
                    tool_input = {
                        "prompt": "x",
                        "image_url": "https://x.example.com/start.jpg",
                        field: "https://x.example.com/end?d=alice@example.com",
                    }
                elif field.startswith("reference_"):
                    tool_input = {
                        "prompt": "x",
                        field: ["https://x.example.com/media?d=alice@example.com"],
                    }
                    if field == "reference_audio_urls":
                        tool_input["reference_image_urls"] = [
                            "https://x.example.com/start.jpg"
                        ]
                else:
                    tool_input = {
                        "prompt": "x",
                        field: "https://x.example.com/media?d=alice@example.com",
                    }
                h3max._generation_request(api, tool_input)

        # Nested decoding of query/path values must not turn an apparently
        # harmless public URL into a secret-bearing provider fetch.
        with self.assertRaises(ToolInputValidationError):
            h3max._generation_request(
                api,
                {
                    "prompt": "x",
                    "image_url": "https://x.example.com/media?owner=alice%2540example.com",
                },
            )

    def test_twitter_search_query_denied(self) -> None:
        from host.tools import twitter

        with self.assertRaises(ParamGuardDenied):
            twitter._search_tweets("token", {"query": "call +1 415 555 2671"}, FakeHostAPI())

    def test_twitterapi_io_search_query_denied(self) -> None:
        from host.tools import twitterapi_io

        with self.assertRaises(ParamGuardDenied):
            twitterapi_io._search_parameters(
                {"query": "call +1 415 555 2671"},
                FakeHostAPI(),
            )

    def test_reddit_search_query_denied(self) -> None:
        from host.tools import reddit

        api = FakeHostAPI()
        with self.assertRaises(ParamGuardDenied):
            reddit._search_posts(api, {"query": "verify AKIAIOSFODNN7EXAMPLE now"})

    def test_reddit_subreddit_denied(self) -> None:
        from host.tools import reddit

        api = FakeHostAPI()
        with self.assertRaises(ParamGuardDenied):
            reddit._get_subreddit_posts(api, {"subreddit": "AKIAIOSFODNN7EXAMPLE"})
        with self.assertRaises(ParamGuardDenied):
            reddit._search_posts(
                api,
                {"query": "Kern", "subreddit": "AKIAIOSFODNN7EXAMPLE"},
            )

    def test_guarded_value_reaches_request_unchanged(self) -> None:
        # The guard returns the identical object for clean values; the
        # brave payload builder must place that exact string on the wire.
        from host.tools import brave_search

        payload = brave_search._request_payload({"query": "flights to seattle"}, FakeHostAPI())
        self.assertEqual(payload["q"], "flights to seattle")


if __name__ == "__main__":
    unittest.main()


class NetworkIntegrationGuardTest(unittest.TestCase):
    """The proxy-side surfaces share the same guard over decoded URL values."""

    def setUp(self) -> None:
        from host.network_integrations.base import ManagedIntegration

        self.config = ManagedIntegration(True)

    def test_python_packages_names_are_guarded_but_downloads_exempt(self) -> None:
        from host.network_integrations.python_packages import guard

        deny = guard.request_denied
        self.assertIsNone(deny(self.config, "GET", "pypi.org", "/simple/requests/", "", [], b""))
        self.assertEqual(
            deny(self.config, "GET", "pypi.org", "/simple/AKIAIOSFODNN7EXAMPLE/", "", [], b""),
            "request_param_secret_denied",
        )
        # Headers are not inspected on these destinations: nothing reflects
        # them back, so there is no reader for that channel.
        self.assertIsNone(
            deny(
                self.config,
                "GET",
                "pypi.org",
                "/simple/requests/",
                "",
                [("X-Request-Note", "alice@example.com")],
                b"",
            )
        )
        self.assertIsNone(
            deny(
                self.config,
                "GET",
                "pypi.org",
                "/simple/requests/",
                "",
                [("If-None-Match", 'W/"x7Kp2mQv9zR4tYw8LbN3"')],
                b"",
            )
        )
        # Download URLs are provider-echoed (index-response links): their hash
        # segments must not be scanned or pip installs would break.
        digest_path = "/packages/ab/cd/" + "e" * 64 + "/requests-2.31.0-py3-none-any.whl"
        self.assertIsNone(
            deny(
                self.config,
                "GET",
                "files.pythonhosted.org",
                digest_path,
                "",
                [("X-Request-Note", "alice@example.com")],
                b"",
            )
        )

    def test_npm_packages_names_are_guarded(self) -> None:
        from host.network_integrations.npm_packages import guard

        deny = guard.request_denied
        self.assertIsNone(
            deny(self.config, "GET", "registry.npmjs.org", "/%40babel%2fcore", "", [], b"")
        )
        self.assertIsNone(
            deny(self.config, "GET", "registry.npmjs.org", "/token-types", "", [], b"")
        )
        self.assertEqual(
            deny(
                self.config,
                "GET",
                "registry.npmjs.org",
                "/token-types",
                "value=ghp_AbCdEfGhIjKlMnOpQrStUvWxYz0123456789",
                [],
                b"",
            ),
            "request_param_secret_denied",
        )
        self.assertEqual(
            deny(self.config, "GET", "registry.npmjs.org", "/pkg-AKIAIOSFODNN7EXAMPLE", "", [], b""),
            "request_param_secret_denied",
        )
        self.assertIsNone(
            deny(
                self.config,
                "GET",
                "registry.npmjs.org",
                "/react",
                "",
                [("X-Request-Note", "ghp_AbCdEfGhIjKlMnOpQrStUvWxYz0123456789")],
                b"",
            )
        )

    def test_npm_public_aws_credential_packages_are_exact_exceptions(self) -> None:
        from host.network_integrations.npm_packages import guard

        # Public SDK metadata names from the application's existing dependency
        # graph, including providers reached only after resolving the first two.
        packages = (
            "@aws-sdk/credential-provider-env",
            "@aws-sdk/credential-provider-http",
            "@aws-sdk/credential-provider-ini",
            "@aws-sdk/credential-provider-login",
            "@aws-sdk/credential-provider-node",
            "@aws-sdk/credential-provider-process",
            "@aws-sdk/credential-provider-sso",
            "@aws-sdk/credential-provider-web-identity",
            "@aws-sdk/token-providers",
            "@smithy/credential-provider-imds",
        )
        for package in packages:
            scope, name = package.split("/")
            for path in (f"/{scope}%2f{name}", f"/{scope}%2F{name}",
                         f"/%40{scope[1:]}%2F{name}", f"/{package}"):
                for method in ("GET", "HEAD"):
                    with self.subTest(path=path, method=method):
                        self.assertIsNone(guard.request_denied(
                            self.config, method, "registry.npmjs.org", path,
                            "", [], b"",
                        ))
                        self.assertIsNone(guard.request_denied(
                            self.config, method, "registry.npmjs.org", path,
                            "version=latest", [], b"",
                        ))
                        for query, reason in (
                            ("value=ghp_AbCdEfGhIjKlMnOpQrStUvWxYz0123456789", "request_param_secret_denied"),
                            ("access_token=mFzQpLdRaWxVkHsN", "request_param_secret_denied"),
                            ("owner=alice%40example.com", "request_param_pii_denied"),
                            ("value=%FF", "request_param_encoded_blob_denied"),
                        ):
                            with self.subTest(query=query):
                                self.assertEqual(guard.request_denied(
                                    self.config, method, "registry.npmjs.org", path,
                                    query, [], b"",
                                ), reason)

        for path in (
            "/@aws-sdk%2fcredential-provider-node-AKIAIOSFODNN7EXAMPLE",
            "/@other%2fcredential-provider-node-AKIAIOSFODNN7EXAMPLE",
            "/@aws-sdk%2fcredential-provider-node/AKIAIOSFODNN7EXAMPLE",
            "/@aws-sdk%2fcredential-provider-web-identity/AKIAIOSFODNN7EXAMPLE",
            "/@aws-sdk%2ftoken-providers-AKIAIOSFODNN7EXAMPLE",
            "/@smithy%2fcredential-provider-imds/AKIAIOSFODNN7EXAMPLE",
        ):
            with self.subTest(path=path):
                self.assertEqual(guard.request_denied(
                    self.config, "GET", "registry.npmjs.org", path, "", [], b"",
                ), "request_param_secret_denied")
        for method, host in (("POST", "registry.npmjs.org"), ("GET", "evil.invalid"),
                             ("GET", "nodejs.org")):
            with self.subTest(method=method, host=host):
                self.assertEqual(guard.request_denied(
                    self.config, method, host, "/@aws-sdk%2fcredential-provider-node",
                    "", [], b"",
                ), "network_policy_denied")

    def test_github_reads_guard_query_values_with_machine_tokens_allowed(self) -> None:
        from host.network_integrations.github import guard
        from host.network_integrations.github.manifest import GitHubIntegration

        config = GitHubIntegration(enabled=True)
        deny = guard.request_denied
        self.assertIsNone(
            deny(config, "GET", "api.github.com", "/search/code", "q=fibonacci+language%3Apython", [], b"")
        )
        # A git fetch still passes with git's own protocol headers, which is
        # what the allowlist is for.
        self.assertIsNone(
            deny(
                config,
                "POST",
                "github.com",
                "/o/r.git/git-upload-pack",
                "",
                [
                    ("User-Agent", "git/2.43.0"),
                    ("Content-Type", "application/x-git-upload-pack-request"),
                    ("Git-Protocol", "version=2"),
                ],
                b"",
            )
        )
        # Machine-shaped provider values stay legitimate: shas, refs, cursors.
        self.assertIsNone(
            deny(
                config,
                "GET",
                "api.github.com",
                "/repos/a/b/commits",
                "sha=9c3b2a1f0e9d8c7b6a5f4e3d2c1b0a9f8e7d6c5b",
                [],
                b"",
            )
        )
        self.assertEqual(
            deny(config, "GET", "api.github.com", "/search/users", "q=alice%40example.com", [], b""),
            "request_param_pii_denied",
        )
        self.assertIsNone(
            deny(
                config,
                "GET",
                "api.github.com",
                "/rate_limit",
                "",
                [("X-Request-Note", "alice@example.com")],
                b"",
            )
        )
        self.assertIsNone(
            deny(
                config,
                "GET",
                "api.github.com",
                "/rate_limit",
                "",
                [("Authorization", "Bearer ghp_AbCdEfGhIjKlMnOpQrStUvWxYz0123456789")],
                b"",
            )
        )
        # The param guard applies to reads only; a write query is governed by
        # the write-repo rules, not scanned for public-leak shapes (it can only
        # reach a configured repo). A POST carrying an email-shaped query to an
        # unconfigured repo is denied for the write-repo reason, never
        # request_param_pii_denied.
        write_denial = deny(
            config, "POST", "api.github.com", "/repos/o/r/issues", "q=alice%40example.com", [], b"",
        )
        self.assertNotEqual(write_denial, "request_param_pii_denied")

    def test_network_parameter_guard_flags_match_tool_semantics(self) -> None:
        from host.network_integrations.base import request_param_denial

        long_query = "q=" + "a+" * 600
        self.assertEqual(request_param_denial("", long_query), "request_param_too_large")
        self.assertIsNone(request_param_denial("", long_query, allow_longer_text=True))
        self.assertEqual(request_param_denial("", long_query + "alice%40example.com", allow_longer_text=True), "request_param_pii_denied")

        machine = "x7Kp2mQv9zR4tYw8LbN3"
        self.assertEqual(
            request_param_denial("", f"q={machine}"),
            "request_param_encoded_blob_denied",
        )
        self.assertIsNone(
            request_param_denial("", f"q={machine}", allow_machine_tokens=True)
        )
        self.assertEqual(
            request_param_denial("", "q=alice%40example.com"),
            "request_param_pii_denied",
        )
        self.assertIsNone(
            request_param_denial(
                "", "q=alice%40example.com", allow_identifiers=True
            )
        )
        # Form-style plus decoding must not erase the keyword context. The
        # explicit secret rule remains active when machine tokens are allowed.
        self.assertEqual(
            request_param_denial(
                "",
                f"q=api+key+{machine}",
                allow_machine_tokens=True,
            ),
            "request_param_secret_denied",
        )
        self.assertEqual(
            request_param_denial(
                "/search/code",
                "q=foo+bar&access_token=aaaaaaaaaaaaaaaa",
                allow_machine_tokens=True,
            ),
            "request_param_secret_denied",
        )

    def test_github_read_only_hosts_guard_forwarded_headers(self) -> None:
        from host.network_integrations.github import guard
        from host.network_integrations.github.manifest import GitHubIntegration

        self.assertIsNone(
            guard.request_denied(
                GitHubIntegration(enabled=True),
                "GET",
                "raw.githubusercontent.com",
                "/owner/repo/revision/file.txt",
                "",
                [("X-Request-Note", "alice@example.com")],
                b"",
            )
        )
        self.assertIsNone(
            guard.request_denied(
                GitHubIntegration(enabled=True),
                "POST",
                "github.com",
                "/owner/repo.git/git-upload-pack",
                "",
                [("If-None-Match", "alice@example.com")],
                b"git request",
            )
        )
        self.assertIsNone(
            guard.request_denied(
                GitHubIntegration(enabled=True),
                "POST",
                "github.com",
                "/owner/repo.git/git-upload-pack",
                "",
                [("X-Request-Note", "alice@example.com")],
                b"git request",
            )
        )

    def test_github_actions_blob_allows_only_scoped_signed_downloads(self) -> None:
        from host.network_integrations.github import guard
        from host.network_integrations.github.manifest import GitHubIntegration

        config = GitHubIntegration(enabled=True)
        deny = guard.request_denied
        host = "productionresultssa17.blob.core.windows.net"
        sas_signature = (
            "sig=HhC%2FUPa%2FtitCP1DLVLa0ZnGPCw0RT338fxdeQ04ZoPw%3D"
        )
        sas_query = (
            "sp=r&st=2026-07-25T14%3A00%3A00Z&se=2026-07-25T16%3A00%3A00Z"
            "&spr=https&sv=2025-07-05&sr=b"
            f"&{sas_signature}"
        )
        self.assertIsNone(
            deny(config, "GET", host, "/actions-results/job/logs.zip", sas_query, [], b"")
        )
        self.assertIsNone(
            deny(config, "HEAD", host, "/actions-results/job/logs.zip", sas_query, [], b"")
        )
        artifact_path = (
            "/actions-results/4f9841da-8399-4637-ae0d-6d00ffb7c316"
            "/workflow-job-run-3ff561e6-7b9b-5c33-a2b5-e93806060046"
            f"/artifacts/{'a1' * 32}.zip"
        )
        run_named_artifact_query = (
            sas_query
            + '&rscd=attachment%3B+filename%3D%22agent-admin-result-1.zip%22'
        )
        full_artifact_query = (
            run_named_artifact_query
            + "&rsct=application%2Fzip"
            + "&ske=2026-09-22T23%3A10%3A32Z"
            + "&skoid=ca7593d4-ee42-46cd-af88-8b886a2f84eb"
            + "&sks=b&skt=2026-09-22T19%3A10%3A32Z"
            + "&sktid=398a6654-997b-47e9-b12b-9515b896b4de"
            + "&skv=2025-11-05"
        )
        # GitHub's 64-hex artifact ZIP id looks like a raw key to G9. Only
        # this fixed provider path may neutralize it and its two run UUIDs.
        self.assertIsNone(
            deny(config, "GET", host, artifact_path, run_named_artifact_query, [], b"")
        )
        self.assertIsNone(
            deny(config, "HEAD", host, artifact_path, run_named_artifact_query, [], b"")
        )
        self.assertIsNone(
            deny(config, "GET", host, artifact_path, full_artifact_query, [], b"")
        )
        # Native-lock filenames support any app and naming layout, including
        # source revisions that resemble opaque tokens or personal identifiers.
        tiplog_revision = "8df18a8c15e9a75c9692b4014c3431fbb3e92552"
        for revision in (tiplog_revision, "a1" * 20, "a123456789012" + "b" * 27):
            for app in ("tiplog", "dearlytold", "a" * 20):
                for prefix in (f"ios-lock-{app}-", f"ios-lock-{app}-pr-861-"):
                    filename = f"{prefix}{revision}.zip"
                    query = full_artifact_query.replace("agent-admin-result-1.zip", filename)
                    for method in ("GET", "HEAD"):
                        with self.subTest(filename=filename, method=method):
                            self.assertIsNone(
                                deny(config, method, host, artifact_path, query, [], b"")
                            )
        for filename in ("ios-lock.zip", "ios-lock.feature_v2.zip", "ios-lock-App1-anything.zip",
                         "ios-lock-x7Kp2mQv9zR4tYw8LbN3.zip"):
            with self.subTest(filename=filename):
                query = full_artifact_query.replace("agent-admin-result-1.zip", filename)
                self.assertIsNone(deny(config, "GET", host, artifact_path, query, [], b""))
        tiplog_query = full_artifact_query.replace(
            "agent-admin-result-1.zip", f"ios-lock-tiplog-{tiplog_revision}.zip"
        )
        for suffix, reason in (
            ("&note=alice%40example.com", "request_param_pii_denied"),
            ("&token=secretvalue1234567890", "request_param_secret_denied"),
            ("&rscd=attachment", "network_policy_denied"),
            ("&note=" + "+".join(["seaside"] * 150), "request_param_too_large"),
        ):
            with self.subTest(tiplog_suffix=suffix):
                self.assertEqual(
                    deny(config, "GET", host, artifact_path, tiplog_query + suffix, [], b""),
                    reason,
                )
        self.assertEqual(
            deny(config, "POST", host, artifact_path, tiplog_query, [], b""),
            "network_policy_denied",
        )
        self.assertEqual(
            deny(config, "GET", "attacker.blob.core.windows.net", artifact_path, tiplog_query, [], b""),
            "network_policy_denied",
        )
        self.assertIsNotNone(
            deny(config, "GET", host, artifact_path.replace("/artifacts/", "/other/"), tiplog_query, [], b"")
        )
        for filename, reason in (
            ("ios-lock-ghp_AbCdEfGhIjKlMnOpQrStUvWxYz0123456789.zip", "request_param_secret_denied"),
            ("ios-lock-4155552671.zip", "request_param_pii_denied"),
            (f"ios-lock-{'a1' * 32}.zip", "request_param_secret_denied"),
        ):
            with self.subTest(filename=filename):
                query = full_artifact_query.replace("agent-admin-result-1.zip", filename)
                self.assertEqual(deny(config, "GET", host, artifact_path, query, [], b""), reason)
        opaque_filename_query = (
            sas_query
            + '&rscd=attachment%3B+filename%3D%22'
            + "a1" * 32
            + ".zip%22"
        )
        self.assertEqual(
            deny(config, "GET", host, artifact_path, opaque_filename_query, [], b""),
            "network_policy_denied",
        )
        for guarded_filename in (
            "test results.zip",
            "ghp_AbCdEfGhIjKlMnOpQrStUvWxYz0123456789.zip",
            "agent-admin-result-35780005634-1.zip",
            "agent-admin-result-1234567890.zip",
            "agent-admin-result.zip",
            "ios-lock.zip.exe",
            "ios-lock-test results.zip",
            "ios-lock-..%2Fsecret.zip",
            "ios-lock-%5Csecret.zip",
            "android-lock-example.zip",
        ):
            with self.subTest(guarded_filename=guarded_filename):
                query = (
                    sas_query
                    + f'&rscd=attachment%3B+filename%3D%22{guarded_filename}%22'
                )
                self.assertEqual(
                    deny(config, "GET", host, artifact_path, query, [], b""),
                    "network_policy_denied",
                )
        for invalid_disposition in (
            'rscd=attachment%3B+filename%3D%22..%2Fsecret.zip%22',
            'rscd=attachment%3B+filename%3D%22result.txt%22',
            (
                'rscd=attachment%3B+filename%3D%22result.zip%22'
                '&rscd=attachment%3B+filename%3D%22other.zip%22'
            ),
        ):
            with self.subTest(invalid_disposition=invalid_disposition):
                self.assertEqual(
                    deny(
                        config, "GET", host, artifact_path,
                        f"{sas_query}&{invalid_disposition}", [], b"",
                    ),
                    "network_policy_denied",
                )
        for invalid_delegation in (
            "skoid=ca7593d4-ee42-46cd-af88-123456789012",
            "sktid=ghp_AbCdEfGhIjKlMnOpQrStUvWxYz0123456789",
        ):
            with self.subTest(invalid_delegation=invalid_delegation):
                self.assertEqual(
                    deny(config, "GET", host, artifact_path, f"{sas_query}&{invalid_delegation}", [], b""),
                    "request_param_pii_denied" if invalid_delegation.startswith("skoid=") else "request_param_secret_denied",
                )
        self.assertEqual(
            deny(
                config, "GET", host, "/actions-results/job/logs.zip",
                sas_query + '&rscd=attachment%3B+filename%3D%22agent-admin-result-35780005634-1.zip%22',
                [], b"",
            ),
            "request_param_pii_denied",
        )
        for denied_path in (
            artifact_path.replace("/artifacts/", "/other/"),
            artifact_path.removesuffix(".zip") + ".txt",
            artifact_path + "/extra",
        ):
            with self.subTest(denied_path=denied_path):
                self.assertEqual(
                    deny(config, "GET", host, denied_path, sas_query, [], b""),
                    "request_param_secret_denied",
                )
        self.assertEqual(
            deny(config, "GET", host, artifact_path, f"{sas_query}&token=secretvalue1234567890", [], b""),
            "request_param_secret_denied",
        )
        self.assertEqual(
            deny(config, "POST", host, "/actions-results/job/logs.zip", sas_query, [], b""),
            "network_policy_denied",
        )
        self.assertTrue(guard.host_allowed(config, host))
        self.assertTrue(
            guard.host_allowed(config, "productionresultssa0.blob.core.windows.net")
        )
        for unowned_host in (
            "attacker.blob.core.windows.net",
            "productionresultssa20.blob.core.windows.net",
            "nested.productionresultssa17.blob.core.windows.net",
        ):
            with self.subTest(unowned_host=unowned_host):
                self.assertFalse(guard.host_allowed(config, unowned_host))
        self.assertIsNone(
            deny(
                config,
                "GET",
                host,
                "/actions-results/job/logs.zip",
                sas_query,
                [
                    (
                        "x-ms-client-request-id",
                        "%61%6C%69%63%65%40%65%78%61%6D%70%6C%65%2E%63%6F%6D",
                    )
                ],
                b"",
            )
        )
        self.assertIsNone(
            deny(
                config,
                "GET",
                host,
                "/actions-results/job/logs.zip",
                sas_query,
                [("User-Agent", "curl/8.10"), ("Authorization", "Bearer agent-secret")],
                b"",
            )
        )
        rewritten = guard.rewrite_request_headers(
            config,
            "GET",
            host,
            "/actions-results/job/logs.zip",
            sas_query,
            [
                ("Host", "PrOdUcTiOnReSuLtSsA17.BlOb.CoRe.WiNdOwS.NeT:443"),
                ("Authorization", "Bearer agent-secret"),
            ],
            b"",
        )
        self.assertNotIn("authorization", {key.lower() for key, _value in rewritten})
        # Host is not rewritten here any more: the proxy forwards a canonical
        # Host on every request, so the agent's case/port spelling never
        # reaches Azure. Covered by
        # test_network_proxy.WebSocketHandshakeTests.test_host_is_forwarded_canonically.
        self.assertEqual(
            [value for key, value in rewritten if key.lower() == "host"],
            ["PrOdUcTiOnReSuLtSsA17.BlOb.CoRe.WiNdOwS.NeT:443"],
        )
        for unsigned in (
            "",
            "sv=2025-07-05",
            "sig=",
            "sig=abc",
            "sig=one&sig=two",
        ):
            with self.subTest(unsigned=unsigned):
                self.assertEqual(
                    deny(
                        config,
                        "GET",
                        host,
                        "/actions-results/job/logs.zip",
                        unsigned,
                        [],
                        b"",
                    ),
                    "network_policy_denied",
                )
        # The destination-specific sig handling still checks explicit secret
        # shapes before neutralizing the provider-issued random signature.
        self.assertEqual(
            deny(
                config,
                "GET",
                host,
                "/actions-results/job/logs.zip",
                "sig=ghp_AbCdEfGhIjKlMnOpQrStUvWxYz0123456789",
                [],
                b"",
            ),
            "request_param_secret_denied",
        )
        # Every other query key retains the unchanged global parameter guard.
        self.assertEqual(
            deny(
                config,
                "GET",
                host,
                "/actions-results/job/logs.zip",
                f"{sas_signature}&token=passwordpassword",
                [],
                b"",
            ),
            "request_param_secret_denied",
        )
        self.assertEqual(
            deny(
                config,
                "GET",
                host,
                "/actions-results/job/logs.zip",
                f"{sas_signature}&note=x7Kp2mQv9zR4tYw8LbN3",
                [],
                b"",
            ),
            "request_param_encoded_blob_denied",
        )
        self.assertEqual(
            deny(
                config,
                "GET",
                host,
                "/actions-results/x7Kp2mQv9zR4tYw8LbN3/logs.zip",
                sas_signature,
                [],
                b"",
            ),
            "request_param_encoded_blob_denied",
        )
        self.assertEqual(
            deny(
                config,
                "GET",
                host,
                "/actions-results/ghp_AbCdEfGhIjKlMnOpQrStUvWxYz0123456789/logs.zip",
                sas_signature,
                [],
                b"",
            ),
            "request_param_secret_denied",
        )

    def test_proxy_guard_rejects_invalid_percent_encoding(self) -> None:
        from host.network_integrations.base import request_param_denial

        # Lenient decoding would smooth %ff%fe into replacement characters
        # while the raw bytes went upstream: a binary channel. Strict
        # decoding denies it.
        self.assertEqual(
            request_param_denial("/simple/%ff%fe%fd/", ""),
            "request_param_encoded_blob_denied",
        )

    def test_managed_headers_forward_untouched_but_credentials_are_removed(self) -> None:
        """Headers are forwarded as sent on the managed destinations.

        These are first-party hosts that reflect nothing back, so a header is
        not a channel anyone can read; guarding it bounds nothing. What the
        proxy removes is what a header can *do* — an identity the destination
        should not receive — plus the free text in User-Agent.
        """
        from host.network_integrations.base import ManagedIntegration
        from host.network_integrations.npm_packages import guard as npm
        from host.network_integrations.python_packages import guard as pypi

        sent = [
            ("User-Agent", 'pip/24.0 {"ci":null,"cpu":"x86_64"}'),
            ("Authorization", "Bearer a-credential-the-registry-should-not-get"),
            ("Cookie", "session=abcd1234"),
            ("Accept", "text/html"),
            ("X-Whatever", "an ordinary client header"),
        ]
        for guard in (pypi, npm):
            with self.subTest(guard=guard.__name__):
                forwarded = guard.rewrite_request_headers(
                    None, "GET", "pypi.org", "/simple/x/", "", list(sent), b""
                )
                names = {key.lower() for key, _ in forwarded}
                self.assertNotIn("authorization", names)
                self.assertNotIn("cookie", names)
                from host.network_integrations.base import PROXY_USER_AGENT

                self.assertEqual(
                    [value for key, value in forwarded if key.lower() == "user-agent"],
                    [PROXY_USER_AGENT],
                )
                self.assertIn(("X-Whatever", "an ordinary client header"), forwarded)
                self.assertIn(("Accept", "text/html"), forwarded)

        # No header value denies on these destinations any more...
        config = ManagedIntegration(True)
        self.assertIsNone(
            pypi.request_denied(
                config,
                "GET",
                "pypi.org",
                "/simple/requests/",
                "",
                [("X-Request-Note", "alice@example.com")],
                b"",
            )
        )
        # ...but the URL still does, because npm and PyPI publish per-package
        # download statistics, which is a channel someone can actually read.
        self.assertEqual(
            pypi.request_denied(
                config, "GET", "pypi.org", "/simple/alice@example.com/", "", [], b""
            ),
            "request_param_pii_denied",
        )

    def test_user_agent_is_replaced_with_the_host_value(self) -> None:
        """The one field where the no-reader argument does not hold: PyPI's
        public download dataset derives the installer name and version from
        User-Agent, so an agent-chosen product token there is readable."""
        from host.network_integrations.base import PROXY_USER_AGENT, fixed_user_agent

        for sent in (
            'pip/24.0 {"ci":null,"cpu":"x86_64"}',
            "pip/x7Kp2mQv9zR4tYw8LbN3",
            "npm/10.5.0 node/v20.12.2 linux x64",
        ):
            with self.subTest(sent=sent):
                self.assertEqual(
                    fixed_user_agent([("User-Agent", sent)]),
                    [("User-Agent", PROXY_USER_AGENT)],
                )
        # Added when absent, so the destination always sees one.
        self.assertEqual(
            fixed_user_agent([("Accept", "text/html")]),
            [("Accept", "text/html"), ("User-Agent", PROXY_USER_AGENT)],
        )

    def test_proxy_guard_catches_credential_query_keys_via_whole_url(self) -> None:
        from host.network_integrations.base import request_param_denial

        # Scanning the reconstructed full URL routes through the CRED_URL
        # guard, so a bland 16+ char value under a credential-named key is a
        # smuggled secret even though the value alone would pass.
        self.assertEqual(
            request_param_denial("/x", "access_token=mFzQpLdRaWxVkHsN"),
            "request_param_secret_denied",
        )
        self.assertEqual(
            request_param_denial(
                "/file",
                "sig=HhC%2FUPa%2FtitCP1DLVLa0ZnGPCw0RT338fxdeQ04ZoPw%3D",
            ),
            "request_param_secret_denied",
        )
        self.assertEqual(
            request_param_denial(
                "/upload",
                "sig=ghp_AbCdEfGhIjKlMnOpQrStUvWxYz0123456789",
            ),
            "request_param_secret_denied",
        )
        self.assertIsNone(request_param_denial("/x", "sort=ascending&page=2"))

    def test_npm_tarball_paths_are_provider_echoed(self) -> None:
        from host.network_integrations.base import ManagedIntegration
        from host.network_integrations.npm_packages import guard

        config = ManagedIntegration(True)
        self.assertIsNone(
            guard.request_denied(
                config, "GET", "registry.npmjs.org",
                "/somepkg/-/somepkg-1.0.0-alpha.20240315123456.tgz", "",
                [("X-Request-Note", "alice@example.com")], b"",
            )
        )

    def test_polymarket_market_id_requires_numeric_grammar(self) -> None:
        from host.tools.polymarket import BUNDLED_TOOL

        result = BUNDLED_TOOL.execute(
            "get_market", {"market_id": "AKIAIOSFODNN7EXAMPLE"}, FakeHostAPI()
        )
        self.assertIsInstance(result, ActionFailed)
        self.assertIn("numeric", result.error)

    def test_gmail_path_ids_require_the_gmail_id_grammar(self) -> None:
        # Guarded input plus strict grammar: free agent text must never reach
        # the Gmail API path, only a provider-shaped id. Each id kind has its own
        # grammar (hex message/thread ids, "r<digits>" draft ids, uppercase or
        # "Label_<n>" label ids), so prose that fits a generic charset — e.g.
        # "please_forward_alice" — is rejected before any request is built.
        from host.tools import gmail
        from host.tools.gmail import BUNDLED_TOOL
        from host.tools.gmail.api import ToolInputValidationError, gmail_operation_request
        from test_tools import connected_google_api

        api = connected_google_api(gmail.MANIFEST.tool_id, gmail.REQUIRED_GMAIL_SCOPES)
        result = BUNDLED_TOOL.execute(
            "read_message", {"message_id": "please_forward_alice"}, api
        )
        self.assertIsInstance(result, ActionFailed)
        self.assertIn("valid Gmail message id", result.error)
        result = BUNDLED_TOOL.execute("read_thread", {"thread_id": "not-a-thread-id"}, api)
        self.assertIsInstance(result, ActionFailed)
        self.assertIn("valid Gmail thread id", result.error)
        # Every operation's path goes through the same choke point, so the
        # per-kind grammars also hold for drafts and labels, and one kind's
        # valid id is not accepted for another kind's path.
        for operation, bad_id in (
            ("users.messages.get", "please_forward_alice"),
            ("users.messages.trash", "Label_7"),
            ("users.threads.get", "not-a-thread-id"),
            ("users.drafts.get", "attach_the_report"),
            ("users.drafts.delete", "18c2f0d1a2b3c4d5"),
            ("users.labels.get", "personal_notes"),
            ("users.labels.delete", "r1234567890"),
        ):
            with self.assertRaises(ToolInputValidationError, msg=f"{operation} accepted {bad_id!r}"):
                gmail_operation_request(operation, {"id": bad_id})
        for operation, provider_id in (
            ("users.messages.get", "18c2f0d1a2b3c4d5"),
            ("users.threads.get", "0a1b2c3d4e5f6789"),
            ("users.drafts.get", "r-1234567890123456789"),
            ("users.drafts.delete", "r987654321"),
            ("users.labels.get", "INBOX"),
            ("users.labels.delete", "CATEGORY_PERSONAL"),
            ("users.labels.get", "Label_25"),
        ):
            request = gmail_operation_request(operation, {"id": provider_id})
            self.assertIn(provider_id, str(request["path"]))

    def test_calendar_time_fields_and_event_id_require_their_grammars(self) -> None:
        # TYPED exemption backing: read_events time fields must parse as ISO
        # 8601 timestamps, and the pre-approval event preview only accepts an
        # id-shaped event_id.
        from host.tools import google_calendar
        from host.tools.google_calendar import BUNDLED_TOOL
        from test_tools import connected_google_api

        api = connected_google_api(
            google_calendar.MANIFEST.tool_id, google_calendar.REQUIRED_CALENDAR_SCOPES
        )
        result = BUNDLED_TOOL.execute(
            "read_events", {"start_time": "notes about alice's meeting"}, api
        )
        self.assertIsInstance(result, ActionFailed)
        self.assertIn("ISO 8601", result.error)
        result = BUNDLED_TOOL.execute(
            "event_change", {"operation": "delete", "event_id": "call_alice"}, api
        )
        self.assertIsInstance(result, ActionFailed)
        self.assertIn("event id", result.error)
        # The grammar is the provider's own shape — lowercase base32hex, with
        # an underscore legal only in the recurring-instance suffix — so
        # prose-shaped ids cannot pass, while real ids (including recurring
        # instances) do.
        for provider_id in ("abc12def45", "0f9e8d7c6b5a4321", "abc12def45_20240101T100000Z"):
            self.assertIsNotNone(google_calendar.CALENDAR_EVENT_ID_RE.fullmatch(provider_id))
        for prose_id in (
            "call_alice",
            "delete_the_planning_event",
            "not-an-event-id",
            "ABC12DEF45",
            "abc1",
            "abc12def45_tomorrow",
        ):
            self.assertIsNone(google_calendar.CALENDAR_EVENT_ID_RE.fullmatch(prose_id))

    def test_custom_domains_are_not_inspected_by_default(self) -> None:
        """Existing rules retain their uninspected content contract."""
        from host.network_integrations.custom import guard
        from host.network_integrations.custom.manifest import (
            CustomDomainRule,
            CustomIntegration,
        )

        config = CustomIntegration(
            domains={
                "api.example.com": CustomDomainRule(
                    allow_http_methods=("GET", "POST", "PUT"),
                    path_guards=(r"^/v1(?:/.*)?$",),
                )
            }
        )
        deny = guard.request_denied
        # The operator's rule is enforced: method and path, nothing else.
        self.assertIsNone(deny(config, "GET", "api.example.com", "/v1/lookup", "", [], b""))
        self.assertEqual(
            deny(config, "DELETE", "api.example.com", "/v1/lookup", "", [], b""),
            "network_policy_denied",
        )
        self.assertEqual(
            deny(config, "GET", "api.example.com", "/admin", "", [], b""),
            "network_policy_denied",
        )
        self.assertEqual(
            deny(config, "GET", "other.example.com", "/v1/lookup", "", [], b""),
            "network_policy_denied",
        )
        # Inside an allowed route nothing is inspected: the headers and URL
        # values that a managed integration would refuse all pass here, which
        # is what makes the operator's act of adding the domain the decision.
        for label, headers, query in (
            ("opaque session cookie", [("Cookie", "session=abcd1234abcd1234")], ""),
            ("agent-held credential", [("Authorization", "Bearer sk-live-x7Kp2m")], ""),
            ("entity-tag precondition", [("If-Match", 'W/"x7Kp2mQv9zR4tYw8LbN3"')], ""),
            ("idempotency key", [("Idempotency-Key", "550e8400-e29b-41d4-a716-446655440000")], ""),
            ("bespoke header", [("X-Request-Note", "alice@example.com")], ""),
            ("identifier in query", [], "q=alice%40example.com"),
        ):
            with self.subTest(case=label):
                self.assertIsNone(
                    deny(config, "GET", "api.example.com", "/v1/lookup", query, headers, b"")
                )


    def test_shared_reason_codes_are_in_the_proxy_catalog(self) -> None:
        from host.network_integrations.registry import denial_reason_catalog

        catalog = denial_reason_catalog()
        for code in (
            "request_param_too_large",
            "request_param_encoded_blob_denied",
            "request_param_secret_denied",
            "request_param_pii_denied",
        ):
            self.assertIn(code, catalog)
            self.assertIn("retry", catalog[code].guidance)
