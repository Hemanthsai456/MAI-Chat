/* Pure, testable helper logic for MAI-Chat (browser global + Node CommonJS). */
(function (root) {
  "use strict";

  const WAKE_RETRY_DELAYS_MS = Object.freeze([2000, 4000, 8000, 15000, 15000, 15000, 15000]);
  const WAKE_ATTEMPT_TIMEOUT_MS = 15000;

  function safeHttpUrl(rawUrl) {
    if (typeof rawUrl !== "string") return null;
    const trimmed = rawUrl.trim();
    if (!trimmed) return null;
    try {
      const parsed = new URL(trimmed);
      if (parsed.protocol === "http:" || parsed.protocol === "https:") {
        return parsed.href;
      }
      return null;
    } catch (_) {
      return null;
    }
  }

  function safeHostFromUrl(rawUrl) {
    if (typeof rawUrl !== "string" || !rawUrl.trim()) return "";
    try {
      return new URL(rawUrl.trim()).hostname || "";
    } catch (_) {
      return "";
    }
  }

  function makeSourceAnchorId(taskId, sourceId) {
    const cleanTask = String(taskId || "ans").replace(/[^a-zA-Z0-9_-]/g, "").slice(0, 48) || "ans";
    const num = Number(sourceId);
    const cleanNum = Number.isInteger(num) && num > 0 ? String(num) : "0";
    return `src-${cleanTask}-${cleanNum}`;
  }

  function getAnswerModeBadge(answerMode) {
    if (answerMode === "llm") return "AI answer";
    if (answerMode === "not_found") return "Not found in the crawled pages";
    return "Taken from the pages";
  }

  function parseCitationSegments(text, validIds) {
    const input = typeof text === "string" ? text : String(text || "");
    if (!input) return [];
    const validSet = new Set();
    if (Array.isArray(validIds)) {
      for (const id of validIds) {
        const n = Number(id);
        if (Number.isInteger(n) && n > 0) validSet.add(n);
      }
    }

    const segments = [];
    const re = /\[(\d{1,3})\]/g;
    let lastIndex = 0;
    let match;

    function pushText(chunk) {
      if (!chunk) return;
      if (segments.length > 0 && segments[segments.length - 1].type === "text") {
        segments[segments.length - 1].text += chunk;
      } else {
        segments.push({ type: "text", text: chunk });
      }
    }

    while ((match = re.exec(input)) !== null) {
      if (match.index > lastIndex) {
        pushText(input.slice(lastIndex, match.index));
      }
      const id = Number(match[1]);
      if (validSet.has(id)) {
        segments.push({ type: "cite", id, raw: match[0] });
      } else {
        pushText(match[0]);
      }
      lastIndex = re.lastIndex;
    }

    if (lastIndex < input.length) {
      pushText(input.slice(lastIndex));
    }
    return segments;
  }

  function buildScopeSummaryModel(crawlSummary, result) {
    const cs = crawlSummary && typeof crawlSummary === "object" ? crawlSummary : {};
    const res = result && typeof result === "object" ? result : {};
    const rawPages = Array.isArray(res.pages) ? res.pages : [];

    const pagesFetched =
      typeof cs.pages_fetched === "number"
        ? cs.pages_fetched
        : typeof cs.pages_crawled === "number"
          ? cs.pages_crawled
          : rawPages.length;

    const hosts = [];
    if (Array.isArray(cs.hosts)) {
      for (const h of cs.hosts) {
        if (h && typeof h === "object" && h.host) {
          hosts.push({
            host: String(h.host),
            origin: h.origin === "external" ? "external" : "primary",
            pages: typeof h.pages === "number" ? h.pages : null,
          });
        }
      }
    } else if (typeof cs.primary_host === "string" && cs.primary_host) {
      hosts.push({ host: cs.primary_host, origin: "primary", pages: cs.primary_pages ?? null });
      if (Array.isArray(cs.external_hosts)) {
        for (const eh of cs.external_hosts) {
          if (typeof eh === "string" && eh) {
            hosts.push({ host: eh, origin: "external", pages: null });
          } else if (eh && typeof eh === "object" && eh.host) {
            hosts.push({ host: String(eh.host), origin: "external", pages: eh.pages ?? null });
          }
        }
      }
    }

    const reasonKeys = ["robots", "scope", "cap", "duplicate", "type", "error"];
    const skippedObj = cs.skipped && typeof cs.skipped === "object" ? cs.skipped : {};
    const skipped = [];
    for (const key of reasonKeys) {
      const val = Number(skippedObj[key] ?? cs[`skipped_${key}`] ?? 0);
      if (Number.isFinite(val) && val > 0) {
        skipped.push({ reason: key, count: val });
      }
    }

    const partial = Boolean(cs.partial || res.partial);
    const partialReason =
      typeof cs.partial_reason === "string" && cs.partial_reason
        ? cs.partial_reason
        : typeof res.partial_reason === "string" && res.partial_reason
          ? res.partial_reason
          : "";

    const jsSuspectedRaw =
      typeof cs.js_suspected === "number"
        ? cs.js_suspected
        : typeof cs.js_suspected_pages === "number"
          ? cs.js_suspected_pages
          : rawPages.filter((p) => p && p.js_suspected).length;
    const jsSuspected = Number.isFinite(Number(jsSuspectedRaw)) ? Math.max(0, Number(jsSuspectedRaw)) : 0;

    return {
      pagesFetched,
      hosts,
      skipped,
      partial,
      partialReason,
      jsSuspected,
    };
  }

  function getWakeRetryDelayMs(attemptIndex) {
    if (!Number.isInteger(attemptIndex) || attemptIndex < 0 || attemptIndex >= WAKE_RETRY_DELAYS_MS.length) {
      return null;
    }
    return WAKE_RETRY_DELAYS_MS[attemptIndex];
  }

  function formatErrorHint(status, data, retryAfterHeader) {
    const serverMsg = data && typeof data.error === "string" ? data.error.trim() : "";
    if (status === 404) {
      return "Session expired or not found — starting a fresh session.";
    }
    if (status === 429) {
      const base = serverMsg || "Rate limit exceeded.";
      const raNum = retryAfterHeader !== undefined && retryAfterHeader !== null ? Number(String(retryAfterHeader).trim()) : NaN;
      if (Number.isFinite(raNum) && raNum > 0) {
        return `${base} Please retry in ${Math.ceil(raNum)}s.`;
      }
      return `${base} Please wait a moment before trying again.`;
    }
    if (status === 0 || status === 502 || status === 503) {
      return serverMsg || "Waking up the server… retrying automatically.";
    }
    return serverMsg || "Request failed.";
  }

  const exported = {
    WAKE_RETRY_DELAYS_MS,
    WAKE_ATTEMPT_TIMEOUT_MS,
    safeHttpUrl,
    safeHostFromUrl,
    makeSourceAnchorId,
    getAnswerModeBadge,
    parseCitationSegments,
    buildScopeSummaryModel,
    getWakeRetryDelayMs,
    formatErrorHint,
  };

  if (root && typeof root === "object") {
    root.MAIChatLogic = exported;
  }
  if (typeof module !== "undefined" && module.exports) {
    module.exports = exported;
  }
})(typeof globalThis !== "undefined" ? globalThis : typeof window !== "undefined" ? window : null);
