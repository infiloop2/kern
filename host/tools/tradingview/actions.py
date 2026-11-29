"""Reviewed actions from https://www.tradingview.com/mcp/docs (2026-11-28)."""

from host.tools.json_types import JSONObject
from host.tools.manifest import ActionSpec, guarded_input, validated_input
from host.tools.shared.inputs import schema


def field(kind: str, description: str) -> JSONObject:
    if kind.endswith("[]"):
        return {"type": "array", "items": {"type": kind[:-2]}, "description": description}
    return {"type": kind, "description": description}


def action(name: str, description: str, required: dict, optional: dict, *, write: bool = False) -> ActionSpec:
    properties = {**required, **optional}
    protections = {}
    if not write:
        for key, spec in properties.items():
            if spec["type"] in ("boolean", "integer", "number") or key == "alert_ids":
                protections[key] = validated_input("Type checked and restricted to the supported numeric range or boolean value.")
            else:
                protections[key] = guarded_input(allow_longer_text=key == "code", allow_identifiers=key in ID_FIELDS,
                                                  allow_machine_tokens=key in ID_FIELDS)
    return ActionSpec(
        id=name, description=description, approval="operator" if write else "direct",
        input_schema=schema(properties, list(required)), input_protections=protections,
        data_policy=("After approval, sends the displayed arguments to the selected TradingView connection."
                     if write else "Sends the listed inputs to TradingView. Returned data enters the agent conversation."),
        output_schema={} if write else schema({"result": field("string", "TradingView text or serialized structured result.")}, ["result"]),
    )


ID_FIELDS = {"watchlist_id", "script_id", "id", "view_id"}

ACTIONS = (
    action('list_watchlists', 'List the connected account’s watchlists.', {}, {}),
    action('get_watchlist', 'Read an owned or publicly shared watchlist by ID.', {
        'watchlist_id': field('string', 'Numeric id of the watchlist; the id from a shared link /watchlists/{id}/ is valid'),
    }, {}),
    action('get_active_watchlist', 'Get the active watchlist. May activate a list or create a default list.', {}, {}, write=True),
    action('create_watchlist', 'Create a watchlist, optionally with initial symbols.', {}, {
        'name': field('string', 'Name of the new watchlist, max 500 chars'),
        'symbols': field('string[]', 'Initial symbols in EXCHANGE:TICKER format'),
    }, write=True),
    action('delete_watchlist', 'Delete the selected watchlist.', {
        'watchlist_id': field('string', 'Numeric id of the watchlist'),
    }, {}, write=True),
    action('add_to_watchlist', 'Add symbols; existing symbols move to the end.', {
        'watchlist_id': field('string', 'Numeric id of the watchlist'),
        'symbols': field('string[]', 'Symbols in EXCHANGE:TICKER format'),
    }, {}, write=True),
    action('remove_from_watchlist', 'Remove specified symbols from a watchlist.', {
        'watchlist_id': field('string', 'Numeric id of the watchlist'),
        'symbols': field('string[]', 'Symbols in EXCHANGE:TICKER format'),
    }, {}, write=True),
    action('update_watchlist', 'Change the watchlist name, description, or both.', {
        'watchlist_id': field('string', 'Numeric id of the watchlist'),
    }, {
        'name': field('string', 'New name, max 500 chars'),
        'description': field('string', 'New description text'),
    }, write=True),
    action('get_ohlcv', 'Read historical OHLCV bars or a summary.', {
        'symbol': field('string', 'Symbol in EXCHANGE:TICKER format, e.g. NASDAQ:NVDA or BINANCE:BTCUSDT; a bare ticker is resolved to one listing, see symbol in the response'),
    }, {
        'interval': field('string', '1m, 5m, 15m, 30m, 1h, 4h, 1D, 1W, M (also 1mo, month). Default 1D'),
        'count': field('integer', 'Max bars in this response, default 300; capped to 5000 for rows and 8000 for columns'),
        'date_from': field('string', 'Inclusive start of the window'),
        'date_to': field('string', 'Inclusive end of the window; pass next_date_to from the previous response to page back'),
        'format': field('string', 'rows (default) or columns, about 40% smaller for large windows'),
        'summary': field('boolean', 'Omit the raw bars and return aggregate statistics only (up to 8000 bars regardless of format)'),
    }),
    action('get_economic_data', 'Read an economic series over a date range.', {
        'symbol': field('string', 'ECONOMICS:<COUNTRY><INDICATOR>, e.g. ECONOMICS:USIRYY'),
    }, {
        'date_from': field('string', 'Start of the series window, inclusive'),
        'date_to': field('string', 'End of the series window, inclusive'),
    }),
    action('get_economic_symbols', 'Find economic series by country or category.', {}, {
        'country': field('string', 'Two-letter country or region code, e.g. US, DE, EU, CN; returns ready-to-use ECONOMICS:* tickers'),
        'category': field('string', 'gdp, lbr, prce, hlth, mny, trd, gov, bsnss, cnsm, hse, txs, enrg, clmt'),
        'search': field('string', 'Substring of the indicator code or name, case-insensitive, e.g. inflation'),
    }),
    action('search_symbols', 'Resolve a symbol or company name.', {
        'query': field('string', 'Ticker, company name or description'),
    }, {
        'type_filter': field('string', 'stock, etf, bond, forex, index, futures, crypto. Default all'),
    }),
    action('get_symbol_data', 'Read selected screener fields for one symbol.', {
        'symbol': field('string', 'Symbol in EXCHANGE:TICKER format'),
    }, {
        'columns': field('string[]', 'Default: name description close change change_abs volume'),
    }),
    action('run_screener', 'Screen a market using TradingView columns, filters, and sort order.', {}, {
        'market': field('string', 'america, crypto, forex, futures, bonds, cfd, uk, germany, india, japan and others. Default america'),
        'filters': field('string', 'JSON object of screener field ranges or index/rating filters.'),
        'sort_by': field('string', 'Column to sort by. Default volume; an unavailable column falls back to volume'),
        'sort_order': field('string', 'asc or desc. Default desc'),
        'limit': field('integer', 'Max rows, default 100, cap 1000'),
        'columns': field('string[]', 'Columns to return'),
        'symbol_types': field('string[]', 'Instrument types, e.g. ["stock"]; sector and industry are rejected'),
        'filter_preset': field('string', 'pullback_with_reversal, breakout_with_volume, oversold_healthy, relative_strength, new_highs'),
        'symbolset': field('string[]', 'Explicit symbol universe, e.g. ["SYML:SP;SPX"]'),
    }),
    action('get_symbol_data_batch', 'Read screener fields for up to 50 symbols.', {
        'symbols': field('string[]', 'Up to 50 symbols, deduplicated; sector and industry symbols land in missing'),
    }, {
        'columns': field('string[]', 'Default: name description close change change_abs volume; unavailable columns are dropped and named in hint'),
    }),
    action('get_screener_columns', 'Discover available screener fields.', {}, {
        'market': field('string', 'stock, etf, crypto, bond, all. Default all'),
        'group': field('string', 'One group with full details, e.g. technicals, price, performance'),
        'search': field('string', 'Substring of the column name or description, case-insensitive, e.g. volume'),
    }),
    action('get_technicals_rating', 'Get technical indicators and ratings for one timeframe.', {
        'symbol': field('string', 'Symbol in EXCHANGE:TICKER format; sector and industry symbols are rejected'),
    }, {
        'interval': field('string', '1m, 5m, 15m, 30m, 1h, 2h, 4h, 1D, 1W, 1M. Default 1D'),
    }),
    action('get_news', 'Find news headlines for a symbol.', {
        'symbol': field('string', 'Symbol in EXCHANGE:TICKER format'),
    }, {
        'lang': field('string', 'en, ru, de, fr, es, pt, it, pl, tr, ar, he, ko, ja, vi, th, ms, id, zh-Hans, zh-Hant, ro, en_IN. Default en'),
        'limit': field('integer', 'Headlines per call, default 25, cap 200'),
        'offset': field('integer', 'Skip this many newest headlines'),
    }),
    action('get_news_story', 'Read an entitled news story by its returned ID.', {
        'id': field('string', 'Story id from get_news, e.g. urn:newsml:mtnewswires.com:20260810:A123:0'),
    }, {
        'lang': field('string', 'ISO 639-1 language code. Default en'),
    }),
    action('get_documents', 'List filings, transcripts, and other company documents.', {
        'symbol': field('string', 'Symbol in EXCHANGE:TICKER format'),
    }, {
        'category': field('string', 'all, annual_reports, quarterly_reports, interim_reports, company_events, insider_transactions, transcripts, presentations, press_releases, other; also accepts 10-K, 10-Q, 8-K'),
        'event': field('string', 'earning or corporate_event'),
        'start_date': field('string', 'RFC3339 start of the event-date window, inclusive; historical windows work'),
        'end_date': field('string', 'RFC3339 end of the event-date window, inclusive'),
        'limit': field('integer', 'Max documents. Default 20'),
    }),
    action('get_document_view', 'Read a document using its returned view ID.', {
        'view_id': field('string', 'View id from get_documents, verbatim; never construct or edit it'),
    }, {}),
    action('get_economic_calendar', 'Read macroeconomic calendar events.', {}, {
        'countries': field('string', 'Comma-separated two-letter country codes plus regions like EU. Default US'),
        'currencies': field('string', 'Comma-separated ISO currency codes, e.g. USD,JPY,EUR'),
        'category': field('string', 'gdp, bonds, business, consumer, goverment, health, housing, labor, money, prices, trade, taxes. Default all'),
        'date_from': field('string', 'UTC. Default today 00:00'),
        'date_to': field('string', 'UTC. Default today 23:59'),
        'min_importance': field('integer', '-1 all, 0 medium and high, 1 high only. Default -1'),
    }),
    action('create_alert', 'Create a simple price alert. Mobile push and popup default on.', {
        'symbol': field('string', 'Symbol in EXCHANGE:TICKER format'),
    }, {
        'conditions': field('string', 'Optional JSON array with one TradingView price condition. Use instead of price and condition.'),
        'price': field('number', 'Price threshold for a simple price condition'),
        'condition': field('string', 'cross, cross_up, cross_down, greater, less. Default cross'),
        'message': field('string', 'Message shown when the alert fires, max 4000 chars'),
        'name': field('string', 'Alert name, max 300 chars'),
        'resolution': field('string', 'Chart resolution the alert is evaluated on: 1, 60 (hour), 1D and others. Default 1'),
        'expiration': field('string', 'ISO expiration time. Default now + 30 days'),
        'auto_deactivate': field('boolean', 'Deactivate after the first fire. Default false'),
        'email': field('boolean', 'Send email on fire. Default false'),
        'mobile_push': field('boolean', 'Send mobile push on fire. Default true'),
        'popup': field('boolean', 'Show popup on fire. Default true'),
    }, write=True),
    action('update_alert', 'Change alert settings and restart the alert.', {
        'alert_id': field('integer', 'Alert id from create_alert or list_alerts'),
    }, {
        'message': field('string', 'New message; omit to keep the current one'),
        'name': field('string', 'New name; omit to keep the current one'),
        'expiration': field('string', 'New ISO expiration; empty string removes expiration (premium); omit to keep the current one'),
        'auto_deactivate': field('boolean', 'New auto-deactivate flag'),
        'email': field('boolean', 'New email flag'),
        'mobile_push': field('boolean', 'New mobile push flag'),
        'popup': field('boolean', 'New popup flag'),
    }, write=True),
    action('delete_alert', 'Delete selected alerts and their fire history.', {
        'alert_ids': field('integer[]', 'Alert ids'),
    }, {}, write=True),
    action('stop_alerts', 'Pause selected alerts, preserving history.', {
        'alert_ids': field('integer[]', 'Alert ids'),
    }, {}, write=True),
    action('restart_alerts', 'Resume selected alerts.', {
        'alert_ids': field('integer[]', 'Alert ids'),
    }, {}, write=True),
    action('list_alerts', 'List alerts, optionally filtering by symbol and active state.', {}, {
        'symbol': field('string', 'Filter by symbol'),
        'active': field('boolean', 'Filter by active state'),
    }),
    action('get_alerts', 'Read details of selected alerts.', {
        'alert_ids': field('integer[]', 'Alert ids'),
    }, {}),
    action('get_alerts_log', 'Read alert firing history.', {}, {
        'days': field('integer', 'Look-back window in days. Default 7'),
        'symbol': field('string', 'Filter by symbol'),
        'limit': field('integer', 'Max events, default 100, cap 2000'),
    }),
    action('search_pine_scripts', 'Search saved, public, or built-in Pine scripts.', {
        'query': field('string', 'Script name, title or short title; published scripts need at least 2 characters'),
    }, {
        'scope': field('string', "all (default), mine (the user's own saved and published scripts), standard (built-ins), public (community publications)"),
        'kind': field('string', 'all (default), indicator, strategy'),
        'limit': field('integer', 'Max scripts, default 20, max 50'),
    }),
    action('get_pine_script_info', 'Inspect a saved script or compile inline Pine source for metadata.', {}, {
        'code': field('string', 'Pine Script source to compile without saving'),
        'script_id': field('string', 'USER;..., PUB;... or STD;... id'),
        'version': field('string', 'Version, e.g. 1.0, only with script_id. Default the latest'),
    }),
    action('get_pine_script_source', 'Read accessible Pine source.', {
        'script_id': field('string', 'USER;..., PUB;... or STD;... id'),
    }, {
        'version': field('string', 'Version, e.g. 1.0. Default the latest'),
    }),
    action('validate_pine_script', 'Check Pine source without saving it.', {
        'code': field('string', 'Full Pine Script source'),
    }, {}),
    action('create_pine_script', 'Compile and save a private Pine script.', {
        'code': field('string', 'Full Pine Script source of the new script'),
    }, {
        'name': field('string', 'Script name, max 128 chars. Default the title from indicator(), strategy() or library()'),
    }, write=True),
    action('update_pine_script', 'Save a new version of an owned Pine script.', {
        'script_id': field('string', "Id of the user's own saved script (USER;...)"),
        'code': field('string', 'The full new source, not a diff'),
    }, {}, write=True),
    action('run_pine_indicator', 'Calculate indicator plots on TradingView.', {
        'symbol': field('string', 'Symbol in EXCHANGE:TICKER format'),
    }, {
        'code': field('string', 'Pine Script source to compile and run without saving'),
        'script_id': field('string', 'USER;..., PUB;... or STD;... id from search_pine_scripts or create_pine_script'),
        'version': field('string', 'Version, e.g. 1.0, only with script_id. Default the latest'),
        'inputs': field('string', 'JSON object mapping Pine input IDs to scalar values.'),
        'timeframe': field('string', '1m, 5m, 15m, 30m, 1h, 4h, 1D, 1W, 1M. Default 1D'),
        'calc_bars_count': field('integer', 'Bars of history to calculate on, default 300, capped by the server limit (calc_bars_limit)'),
        'return_bars': field('integer', 'Latest bars of values to return, default 50, max 1000'),
        'format': field('string', 'rows (default, [{t, plots: {plot_id: value}}]) or columns ({t: [], plots: {plot_id: []}})'),
    }),
    action('run_pine_backtest', 'Run a strategy simulation and return TradingView’s performance report.', {
        'symbol': field('string', 'Symbol in EXCHANGE:TICKER format'),
    }, {
        'code': field('string', 'Pine strategy source to compile and backtest without saving'),
        'script_id': field('string', 'USER;..., PUB;... or STD;... strategy id from search_pine_scripts or create_pine_script'),
        'version': field('string', 'Version, e.g. 1.0, only with script_id. Default the latest'),
        'inputs': field('string', 'JSON object mapping Pine input IDs to scalar values.'),
        'timeframe': field('string', '1m, 5m, 15m, 30m, 1h, 4h, 1D, 1W, 1M. Default 1D'),
        'date_from': field('string', 'Start of the backtest period; enables Deep Backtesting (plan permitting)'),
        'date_to': field('string', 'Inclusive end of the period, default now; requires date_from'),
        'include_trades': field('integer', 'Latest closed trades to return, default 20, max 200'),
        'include_raw': field('boolean', 'Also return raw_performance with every metric as the server sent it'),
    }),
)
BY_ID = {item.id: item for item in ACTIONS}
