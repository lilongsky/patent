# Web history MCP

`mcp-web-history` exposes one stdio MCP tool, `check_web_history`.  It checks
Wayback CDX captures first and Common Crawl collection indexes second, then
replays only captures whose indexed URL, capture timestamp, response range and
body are verified.  Every index response, replay/range response and decoded
body is written once below the caller supplied artifact directory and is
addressed by a SHA-256 hash in the result receipt.

The tool requires explicit absolute `workspace_root`, `output_file` and
`artifact_dir` paths.  It never searches for a case or reads a global client
configuration.  Set `MCP_CALLER_WORKSPACE_ROOT` in the launcher environment,
as the shared MCP launcher does for other repository services.

Run from the isolated dependency project with:

```sh
uv run --directory mcp_servers_mac/web_history python main.py
```

The service accepts the two workflow modes `corroborate_claimed_date` and
`find_pre_cutoff_version`.  A bounded time slice returns `next_cursor`. Continue
by pointing `resume_from` at the previous receipt and its SHA-256 (the cursor
is carried by that receipt):

```json
{
  "resume_from": {
    "result_file": "attempts/fetch_NPL_web_page/attempt_001/result.json",
    "result_sha256": "<sha256 of that receipt>"
  }
}
```

Only a receipt with a non-null `next_cursor` can continue. A terminal
twelve-collection or three-capture budget result cannot reset those budgets.

Provider references: [Wayback CDX](https://github.com/internetarchive/wayback/tree/master/wayback-cdx-server),
[Common Crawl index API](https://pywb.readthedocs.io/en/latest/manual/cdxserver_api.html),
and [Common Crawl collection index](https://index.commoncrawl.org/collinfo.json).
