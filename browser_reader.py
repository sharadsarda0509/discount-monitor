#!/usr/bin/env python3
"""Batch browser-context requests through Scrapfly; keep Amazon on Jina Reader."""

import json
from typing import Any, Dict, List, Optional
from urllib.parse import urlparse

import jina_reader
import scrapfly_reader


_FETCH_JS = r"""
async ({calls, waitCookie, settleMs}) => {
  const sleep = ms => new Promise(resolve => setTimeout(resolve, ms));
  if (waitCookie) {
    const deadline = Date.now() + (settleMs || 15000);
    while (Date.now() < deadline) {
      if (document.cookie.split(";").some(c => c.trim().startsWith(waitCookie + "="))) break;
      await sleep(250);
    }
  } else if (settleMs) {
    await sleep(settleMs);
  }
  const results = [];
  for (const call of calls) {
    let result;
    for (let attempt = 0; attempt < 3; attempt++) {
      try {
        const response = await fetch(call.url, {
          method: call.method || "GET",
          headers: call.headers || {},
          body: call.body || undefined,
          credentials: call.credentials || "same-origin",
        });
        result = {status: response.status, text: await response.text()};
      } catch (error) {
        result = {status: 0, text: String(error)};
      }
      if (!waitCookie || ![0, 202].includes(result.status) || attempt === 2) break;
      await sleep(1500);
    }
    results.push(result);
  }
  return results;
}
"""


def is_configured() -> bool:
    return scrapfly_reader.is_enabled() or jina_reader.is_enabled()


def has_scraping_browser() -> bool:
    return scrapfly_reader.is_enabled()


def browser_fetch(origin: str, calls: List[Dict[str, Any]],
                  timeout_ms: int = 120000, settle_ms: int = 0,
                  wait_cookie: Optional[str] = None,
                  set_cookies: Optional[List[Dict[str, Any]]] = None) -> Optional[List[Dict[str, Any]]]:
    """Keep ordered API responses in one residential browser session.

    HTTP-only forwarding cannot replace browser execution for Zepto's WAF cookie
    and cross-origin fetch. Scrapfly navigates to origin before evaluating JS.
    """
    if not calls:
        return []
    host = urlparse(origin).hostname or ""
    if jina_reader.is_enabled() and (host == "amazon.in" or host.endswith(".amazon.in")):
        return jina_reader.fetch(calls)
    if not scrapfly_reader.is_enabled():
        return None
    config = {"calls": calls, "waitCookie": wait_cookie, "settleMs": settle_ms}
    script = f"return ({_FETCH_JS})({json.dumps(config)});"
    cookies = {cookie["name"]: cookie["value"] for cookie in set_cookies or []}
    response = scrapfly_reader.fetch(
        origin, render_js=True, cookies=cookies or None, js=script, timeout_ms=timeout_ms,
    )
    if response["status"] != 200:
        raise RuntimeError(f"Scrapfly browser navigation failed (HTTP {response['status']})")
    results = response.get("js_result")
    if not isinstance(results, list) or len(results) != len(calls):
        raise ValueError("Scrapfly did not return every browser API response")
    for result in results:
        if (not isinstance(result, dict)
                or type(result.get("status")) is not int
                or not isinstance(result.get("text"), str)):
            raise ValueError("Scrapfly returned an invalid browser API response")
    print(f"[scrapfly] browser batch: {len(calls)} call(s), cost={response.get('cost', 0)}")
    return results
