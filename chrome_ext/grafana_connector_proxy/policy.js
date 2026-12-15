// Browser-side L7 capability, SQL guardrail & multi-instance policy gateway for grafana-connector.
// Pure JS (zero Chrome API calls). Enforced inside Chrome BEFORE any network call reaches Grafana.

(function (root) {
  "use strict";

  const DEFAULT_PROTECTED_INSTANCES = Object.freeze(["prod", "*-prod", "prod-*"]);

  const DEFAULT_INSTANCE_SETTINGS = Object.freeze({
    enabled: true,
    allowSql: true,
    tabOnly: false,
  });

  const DEFAULT_POLICY = Object.freeze({
    enabled: true,
    accessMode: "read_only", // "read_only" | "selected_instances" | "all_instances"
    writableInstances: [],
    writeExpiresAt: null, // epoch ms or null
    approvalMode: "high_risk", // "high_risk" | "all_writes"
    protectedInstances: DEFAULT_PROTECTED_INSTANCES,
    instanceSettings: {},
  });

  const ALLOWED_METHODS = new Set(["GET", "POST", "PUT", "DELETE"]);

  // Permanent hard denylist top-level /api/<seg0> prefixes (blocked for BOTH read and write)
  const HARD_DENIED_PREFIXES = new Set([
    "admin",
    "users",
    "org",
    "orgs",
    "teams",
    "access-control",
    "auth",
    "serviceaccounts",
    "plugins",
  ]);

  // Prefix-matched hard denylist segments (/api/alert-notifications*, /api/snapshots*, /api/login*, /api/logout*)
  const HARD_DENIED_STARTS_WITH = [
    "alert-notifications",
    "snapshots",
    "login",
    "logout",
  ];

  // Provisioning sub-paths permanently blocked for non-GET methods
  const PROVISIONING_WRITE_DENIED_STARTS_WITH = [
    "contact-points",
    "policies",
    "templates",
    "mute-timings",
  ];

  const LOKI_ALLOWED_ENDPOINTS = new Set([
    "labels",
    "series",
    "query_range",
    "query",
  ]);

  const ALLOWED_SQL_FIRST_TOKENS = new Set([
    "SELECT",
    "WITH",
    "SHOW",
    "DESCRIBE",
    "DESC",
    "EXPLAIN",
    "VALUES",
  ]);

  const FORBIDDEN_SQL_KEYWORDS = [
    "INSERT",
    "UPDATE",
    "DELETE",
    "DROP",
    "ALTER",
    "CREATE",
    "TRUNCATE",
    "REPLACE",
    "MERGE",
    "UPSERT",
    "GRANT",
    "REVOKE",
    "COPY",
    "CALL",
    "EXEC",
    "EXECUTE",
    "ATTACH",
    "DETACH",
    "VACUUM",
    "ANALYZE",
    "SET",
    "DO",
    "LOAD",
    "IMPORT",
    "LOCK",
    "UNLOCK",
    "KILL",
    "FLUSH",
    "RESET",
    "PURGE",
    "RENAME",
    "COMMENT",
  ];

  const FORBIDDEN_SQL_KEYWORD_RE = new RegExp(
    `\\b(${FORBIDDEN_SQL_KEYWORDS.join("|")})\\b`,
    "i"
  );

  const FORBIDDEN_SQL_PHRASE_RE = /\bINTO\s+(OUTFILE|DUMPFILE)\b/i;

  const SQL_DATASOURCE_HINTS = [
    "greptimedb",
    "postgres",
    "mysql",
    "mssql",
    "clickhouse",
    "sqlite",
    "mariadb",
    "snowflake",
    "bigquery",
    "redshift",
    "trino",
    "athena",
    "duckdb",
    "oracle",
  ];

  function globToRegExp(globPat) {
    const escaped = String(globPat)
      .toLowerCase()
      .replace(/[.+^${}()|[\]\\]/g, "\\$&")
      .replace(/\*/g, ".*")
      .replace(/\?/g, ".");
    return new RegExp(`^${escaped}$`);
  }

  function isInstanceProtected(name, patterns) {
    const s = String(name || "").trim().toLowerCase();
    if (!s) return false;
    const list =
      Array.isArray(patterns) && patterns.length
        ? patterns
        : DEFAULT_PROTECTED_INSTANCES;
    return list.some((pat) => globToRegExp(pat).test(s));
  }

  function normalizeInstanceSettings(rawMap) {
    const out = {};
    if (!rawMap || typeof rawMap !== "object" || Array.isArray(rawMap)) {
      return out;
    }
    for (const [key, val] of Object.entries(rawMap)) {
      const name = String(key || "").trim();
      if (!name || !val || typeof val !== "object") continue;
      out[name] = {
        enabled: val.enabled !== false,
        allowSql: val.allowSql !== false,
        tabOnly: Boolean(val.tabOnly),
      };
    }
    return out;
  }

  function getInstanceSettings(effPolicy, instanceName) {
    const raw =
      effPolicy &&
      effPolicy.instanceSettings &&
      effPolicy.instanceSettings[instanceName];
    if (!raw || typeof raw !== "object") {
      return { ...DEFAULT_INSTANCE_SETTINGS };
    }
    return {
      enabled: raw.enabled !== false,
      allowSql: raw.allowSql !== false,
      tabOnly: Boolean(raw.tabOnly),
    };
  }

  function normalizePolicy(raw, nowMs = Date.now()) {
    const src = raw && typeof raw === "object" ? raw : {};
    const enabled = src.enabled !== false;
    let accessMode = [
      "read_only",
      "selected_instances",
      "all_instances",
    ].includes(src.accessMode)
      ? src.accessMode
      : "read_only";

    const writableInstances = Array.isArray(src.writableInstances)
      ? Array.from(
          new Set(
            src.writableInstances
              .map((x) => String(x || "").trim())
              .filter(Boolean)
          )
        )
      : [];

    let writeExpiresAt =
      typeof src.writeExpiresAt === "number" &&
      Number.isFinite(src.writeExpiresAt)
        ? src.writeExpiresAt
        : null;

    let leaseExpired = false;
    if (
      accessMode !== "read_only" &&
      writeExpiresAt !== null &&
      nowMs >= writeExpiresAt
    ) {
      accessMode = "read_only";
      writeExpiresAt = null;
      leaseExpired = true;
    }

    const approvalMode =
      src.approvalMode === "all_writes" ? "all_writes" : "high_risk";
    const protectedInstances =
      Array.isArray(src.protectedInstances) && src.protectedInstances.length
        ? Array.from(
            new Set(
              src.protectedInstances
                .map((x) => String(x || "").trim())
                .filter(Boolean)
            )
          )
        : Array.from(DEFAULT_PROTECTED_INSTANCES);

    const instanceSettings = normalizeInstanceSettings(src.instanceSettings);

    return {
      enabled,
      accessMode,
      writableInstances,
      writeExpiresAt,
      leaseExpired,
      approvalMode,
      protectedInstances,
      instanceSettings,
    };
  }

  function parseAndValidatePath(rawPath, extraParams) {
    if (typeof rawPath !== "string" || !rawPath.startsWith("/")) {
      return {
        ok: false,
        errorKind: "bad_request",
        error: `Invalid request path: ${rawPath}`,
      };
    }
    if (
      rawPath.startsWith("//") ||
      rawPath.includes("\\") ||
      rawPath.includes("\0") ||
      rawPath.includes("#")
    ) {
      return {
        ok: false,
        errorKind: "bad_request",
        error: `Malformed request path: ${rawPath}`,
      };
    }

    const qIdx = rawPath.indexOf("?");
    const pathname = qIdx >= 0 ? rawPath.slice(0, qIdx) : rawPath;
    const rawQuery = qIdx >= 0 ? rawPath.slice(qIdx + 1) : "";

    if (pathname.includes("//")) {
      return {
        ok: false,
        errorKind: "bad_request",
        error: `Empty path segment in ${pathname}`,
      };
    }

    const rawParts = pathname.split("/");
    // rawParts[0] is "" because pathname starts with "/"
    if (rawParts.length < 3 || rawParts[1] !== "api") {
      return {
        ok: false,
        errorKind: "forbidden",
        error: `Only Grafana /api/* paths are permitted by browser proxy (got ${pathname})`,
      };
    }

    const segments = [];
    for (let i = 2; i < rawParts.length; i++) {
      const part = rawParts[i];
      if (!part || part === "." || part === "..") {
        return {
          ok: false,
          errorKind: "bad_request",
          error: `Illegal path segment in ${pathname}`,
        };
      }
      const lowerPart = part.toLowerCase();
      if (
        lowerPart.includes("%2f") ||
        lowerPart.includes("%5c") ||
        lowerPart.includes("%00")
      ) {
        return {
          ok: false,
          errorKind: "forbidden",
          error: `Blocked encoded path traversal segment in ${pathname}`,
        };
      }
      let decoded;
      try {
        decoded = decodeURIComponent(part);
      } catch (_err) {
        return {
          ok: false,
          errorKind: "bad_request",
          error: `Invalid URL encoding in ${pathname}`,
        };
      }
      if (
        !decoded ||
        decoded === "." ||
        decoded === ".." ||
        decoded.includes("/") ||
        decoded.includes("\\") ||
        decoded.includes("\0")
      ) {
        return {
          ok: false,
          errorKind: "forbidden",
          error: `Blocked encoded path traversal segment in ${pathname}`,
        };
      }
      segments.push(decoded);
    }

    const query = new URLSearchParams(rawQuery);
    if (extraParams && typeof extraParams === "object") {
      for (const [k, v] of Object.entries(extraParams)) {
        if (Array.isArray(v)) {
          for (const item of v) {
            if (item !== undefined && item !== null && item !== "") {
              query.append(k, String(item));
            }
          }
        } else if (v !== undefined && v !== null && v !== "") {
          query.set(k, String(v));
        }
      }
    }

    const canonicalPathname =
      "/api/" + segments.map((s) => encodeURIComponent(s)).join("/");
    const qs = query.toString();
    const canonicalUrlPath = qs ? `${canonicalPathname}?${qs}` : canonicalPathname;
    return { ok: true, segments, query, canonicalPathname, canonicalUrlPath };
  }

  function stripSqlCommentsAndLiterals(sql) {
    const out = [];
    const n = sql.length;
    let i = 0;

    while (i < n) {
      const ch = sql[i];
      const next = i + 1 < n ? sql[i + 1] : "";

      // Single-line comment: -- ...
      if (ch === "-" && next === "-") {
        out.push(" ");
        i += 2;
        while (i < n && sql[i] !== "\n") i++;
        continue;
      }

      // MySQL single-line comment: # ...
      if (ch === "#") {
        out.push(" ");
        i += 1;
        while (i < n && sql[i] !== "\n") i++;
        continue;
      }

      // Block comment: /* ... */ (reject MySQL executable comments /*! ... */ and unclosed comments)
      if (ch === "/" && next === "*") {
        if (i + 2 < n && sql[i + 2] === "!") {
          return {
            ok: false,
            error: "MySQL conditional executable comments (/*! ... */) are forbidden in read-only SQL.",
          };
        }
        out.push(" ");
        i += 2;
        let depth = 1;
        while (i < n && depth > 0) {
          if (sql[i] === "/" && i + 1 < n && sql[i + 1] === "*") {
            depth++;
            i += 2;
          } else if (sql[i] === "*" && i + 1 < n && sql[i + 1] === "/") {
            depth--;
            i += 2;
          } else {
            i++;
          }
        }
        if (depth > 0) {
          return { ok: false, error: "Unclosed block comment in SQL query." };
        }
        continue;
      }

      // Single-quoted string literal: '...' (handles '' and \' escapes)
      if (ch === "'") {
        out.push(" ");
        i += 1;
        let closed = false;
        while (i < n) {
          if (sql[i] === "\\") {
            i += 2;
            continue;
          }
          if (sql[i] === "'") {
            if (i + 1 < n && sql[i + 1] === "'") {
              i += 2;
              continue;
            }
            i += 1;
            closed = true;
            break;
          }
          i += 1;
        }
        if (!closed) {
          return { ok: false, error: "Unclosed single-quoted string literal in SQL query." };
        }
        continue;
      }

      // Double-quoted identifier/literal: "..." (handles "" escapes)
      if (ch === '"') {
        out.push(" ");
        i += 1;
        let closed = false;
        while (i < n) {
          if (sql[i] === '"') {
            if (i + 1 < n && sql[i + 1] === '"') {
              i += 2;
              continue;
            }
            i += 1;
            closed = true;
            break;
          }
          i += 1;
        }
        if (!closed) {
          return { ok: false, error: "Unclosed double-quoted literal in SQL query." };
        }
        continue;
      }

      // PostgreSQL dollar-quoted string: $$...$$ or $tag$...$tag$
      if (ch === "$") {
        const rest = sql.slice(i);
        const tagMatch = rest.match(/^\$([A-Za-z_][A-Za-z0-9_]*)?\$/);
        if (tagMatch) {
          const tag = tagMatch[0];
          const closeIdx = sql.indexOf(tag, i + tag.length);
          if (closeIdx === -1) {
            return { ok: false, error: "Unclosed dollar-quoted string in SQL query." };
          }
          out.push(" ");
          i = closeIdx + tag.length;
          continue;
        }
      }

      out.push(ch);
      i += 1;
    }

    return { ok: true, text: out.join("") };
  }

  function validateReadOnlySql(sql) {
    if (typeof sql !== "string" || !sql.trim()) {
      return { ok: false, error: "SQL query must be a non-empty string." };
    }

    const stripped = stripSqlCommentsAndLiterals(sql);
    if (!stripped.ok) {
      return stripped;
    }

    // Remove trailing semicolons only if nothing follows them
    const cleaned = stripped.text.replace(/(?:\s*;\s*)+$/, "").trim();
    if (!cleaned) {
      return { ok: false, error: "SQL query is empty after stripping comments." };
    }

    if (cleaned.includes(";")) {
      return {
        ok: false,
        error: "Multi-statement SQL queries (containing ';') are forbidden.",
      };
    }

    const firstMatch = cleaned.match(/^([A-Za-z_][A-Za-z0-9_]*)/);
    if (!firstMatch) {
      return {
        ok: false,
        error: "SQL query must start with a read-only statement keyword (SELECT, WITH, SHOW, DESCRIBE, DESC, EXPLAIN, VALUES).",
      };
    }

    const firstToken = firstMatch[1].toUpperCase();
    if (!ALLOWED_SQL_FIRST_TOKENS.has(firstToken)) {
      return {
        ok: false,
        error: `SQL statement starting with '${firstToken}' is forbidden; only read-only statements (${Array.from(
          ALLOWED_SQL_FIRST_TOKENS
        ).join(", ")}) are permitted.`,
      };
    }

    const phraseMatch = cleaned.match(FORBIDDEN_SQL_PHRASE_RE);
    if (phraseMatch) {
      return {
        ok: false,
        error: `SQL query contains forbidden clause '${phraseMatch[0].toUpperCase()}'.`,
      };
    }

    const kwMatch = cleaned.match(FORBIDDEN_SQL_KEYWORD_RE);
    if (kwMatch) {
      return {
        ok: false,
        error: `SQL query contains forbidden keyword '${kwMatch[1].toUpperCase()}' (mutations and DDL/DCL are permanently blocked).`,
      };
    }

    return { ok: true };
  }

  function isSqlDatasourceType(dsType) {
    const low = String(dsType || "").trim().toLowerCase();
    if (!low) return false;
    if (low === "sql" || low.endsWith("-sql") || low.includes("sql-")) return true;
    return SQL_DATASOURCE_HINTS.some((hint) => low.includes(hint));
  }

  function isSqlQueryItem(item) {
    if (!item || typeof item !== "object") return false;
    if (item.rawSql !== undefined && item.rawSql !== null) return true;
    if (item.sql !== undefined && item.sql !== null) return true;
    if (item.rawQuery === true) return true;
    if (String(item.type || "").trim().toLowerCase() === "sql") return true;
    const dsType =
      (item.datasource && typeof item.datasource === "object" && item.datasource.type) ||
      item.datasourceType ||
      "";
    if (isSqlDatasourceType(dsType)) return true;
    return false;
  }

  function extractSqlStrings(item) {
    const candidates = [];
    if (item.rawSql !== undefined && item.rawSql !== null) {
      candidates.push(item.rawSql);
    }
    if (item.sql !== undefined && item.sql !== null) {
      candidates.push(item.sql);
    }
    if (!candidates.length) {
      if (item.query !== undefined && item.query !== null) {
        candidates.push(item.query);
      } else if (item.expr !== undefined && item.expr !== null) {
        candidates.push(item.expr);
      }
    }
    return candidates;
  }

  function deny(error, errorKind = "forbidden") {
    return { allowed: false, errorKind, error };
  }

  function parseJsonObjectBody(rawBody, label) {
    if (typeof rawBody !== "string" || !rawBody.trim()) {
      return { ok: false, error: `${label} requires a JSON object body.` };
    }
    let doc;
    try {
      doc = JSON.parse(rawBody);
    } catch (_err) {
      return { ok: false, error: `${label} body must be valid JSON.` };
    }
    if (!doc || typeof doc !== "object" || Array.isArray(doc)) {
      return { ok: false, error: `${label} body must be a JSON object.` };
    }
    return { ok: true, doc };
  }

  function checkHardDenylist(method, segs) {
    const s0 = segs[0].toLowerCase();

    if (HARD_DENIED_PREFIXES.has(s0)) {
      return deny(
        `Endpoint /api/${segs.join("/")} is permanently forbidden by browser proxy security policy.`
      );
    }

    for (const prefix of HARD_DENIED_STARTS_WITH) {
      if (s0 === prefix || s0.startsWith(prefix)) {
        return deny(
          `Endpoint /api/${segs.join("/")} is permanently forbidden by browser proxy security policy.`
        );
      }
    }

    // /api/datasources for any non-GET method
    if (s0 === "datasources" && method !== "GET") {
      return deny(
        `Mutating Grafana datasources (${method} /api/${segs.join("/")}) is permanently forbidden by browser proxy security policy.`
      );
    }

    // Provisioning notification / policy / template / mute-timing writes
    if (
      method !== "GET" &&
      segs.length >= 3 &&
      s0 === "v1" &&
      segs[1].toLowerCase() === "provisioning"
    ) {
      const s2 = segs[2].toLowerCase();
      for (const prefix of PROVISIONING_WRITE_DENIED_STARTS_WITH) {
        if (s2 === prefix || s2.startsWith(prefix)) {
          return deny(
            `Mutating Grafana provisioning resource (${method} /api/${segs.join("/")}) is permanently forbidden by browser proxy security policy.`
          );
        }
      }
    }

    return null;
  }

  function classifyRoute(method, segs, _query, rawBody) {
    const hardDenied = checkHardDenylist(method, segs);
    if (hardDenied) return hardDenied;

    // ----------------------------------------- GET (Read-Only)
    if (method === "GET") {
      if (segs.length === 1 && segs[0] === "user") {
        return { allowed: true, isWrite: false, tier: "READ", action: "get_user", target: "User" };
      }
      if (segs.length === 1 && segs[0] === "datasources") {
        return { allowed: true, isWrite: false, tier: "READ", action: "list_datasources", target: "Datasources" };
      }
      if (segs.length === 2 && segs[0] === "frontend" && segs[1] === "settings") {
        return { allowed: true, isWrite: false, tier: "READ", action: "frontend_settings", target: "FrontendSettings" };
      }

      // Loki proxy read-only routes:
      // /api/datasources/proxy/uid/<uid>/loki/api/v1/{labels,series,query_range,query}
      // /api/datasources/proxy/uid/<uid>/loki/api/v1/label/<name>/values
      if (
        segs[0] === "datasources" &&
        segs[1] === "proxy" &&
        segs[2] === "uid" &&
        segs[4] === "loki" &&
        segs[5] === "api" &&
        segs[6] === "v1"
      ) {
        const uid = segs[3];
        if (segs.length === 8 && LOKI_ALLOWED_ENDPOINTS.has(segs[7])) {
          return {
            allowed: true,
            isWrite: false,
            tier: "READ",
            action: `loki_${segs[7]}`,
            target: `Loki/${uid}/${segs[7]}`,
          };
        }
        if (segs.length === 10 && segs[7] === "label" && segs[9] === "values") {
          return {
            allowed: true,
            isWrite: false,
            tier: "READ",
            action: "loki_label_values",
            target: `Loki/${uid}/label/${segs[8]}/values`,
          };
        }
      }

      // Dashboards & Folders read
      if (segs.length === 1 && segs[0] === "search") {
        return { allowed: true, isWrite: false, tier: "READ", action: "search", target: "Search" };
      }
      if (segs.length === 3 && segs[0] === "dashboards" && segs[1] === "uid") {
        return {
          allowed: true,
          isWrite: false,
          tier: "READ",
          action: "get_dashboard",
          target: `Dashboard/${segs[2]}`,
        };
      }
      if (segs.length === 1 && segs[0] === "folders") {
        return { allowed: true, isWrite: false, tier: "READ", action: "list_folders", target: "Folders" };
      }
      if (segs.length === 2 && segs[0] === "folders") {
        return {
          allowed: true,
          isWrite: false,
          tier: "READ",
          action: "get_folder",
          target: `Folder/${segs[1]}`,
        };
      }

      // Alerting & Annotations read
      if (
        segs.length === 3 &&
        segs[0] === "v1" &&
        segs[1] === "provisioning" &&
        segs[2] === "alert-rules"
      ) {
        return {
          allowed: true,
          isWrite: false,
          tier: "READ",
          action: "list_alert_rules",
          target: "AlertRules",
        };
      }
      if (
        segs.length === 4 &&
        segs[0] === "v1" &&
        segs[1] === "provisioning" &&
        segs[2] === "alert-rules"
      ) {
        return {
          allowed: true,
          isWrite: false,
          tier: "READ",
          action: "get_alert_rule",
          target: `AlertRule/${segs[3]}`,
        };
      }
      if (
        segs.length === 5 &&
        segs[0] === "alertmanager" &&
        segs[1] === "grafana" &&
        segs[2] === "api" &&
        segs[3] === "v2" &&
        (segs[4] === "alerts" || segs[4] === "silences")
      ) {
        return {
          allowed: true,
          isWrite: false,
          tier: "READ",
          action: `list_${segs[4]}`,
          target: `Alertmanager/${segs[4]}`,
        };
      }
      if (segs.length === 1 && segs[0] === "annotations") {
        return {
          allowed: true,
          isWrite: false,
          tier: "READ",
          action: "list_annotations",
          target: "Annotations",
        };
      }

      return deny(`Endpoint GET /api/${segs.join("/")} is not in the browser proxy allowlist.`);
    }

    // ----------------------------------------- POST
    if (method === "POST") {
      // Session token rotation maintenance (READ tier, empty body required)
      if (
        segs.length === 3 &&
        segs[0] === "user" &&
        segs[1] === "auth-tokens" &&
        segs[2] === "rotate"
      ) {
        if (rawBody !== null && rawBody !== undefined && String(rawBody).trim() !== "") {
          return deny(
            "POST /api/user/auth-tokens/rotate must have an empty body.",
            "bad_request"
          );
        }
        return {
          allowed: true,
          isWrite: false,
          tier: "READ",
          action: "rotate_auth_token",
          target: "AuthTokenRotate",
        };
      }

      // Unified query: POST /api/ds/query (READ tier + SQL guardrail)
      if (segs.length === 2 && segs[0] === "ds" && segs[1] === "query") {
        const parsed = parseJsonObjectBody(rawBody, "POST /api/ds/query");
        if (!parsed.ok) {
          return deny(parsed.error, "bad_request");
        }
        const queries = parsed.doc.queries;
        if (!Array.isArray(queries) || queries.length === 0) {
          return deny(
            "POST /api/ds/query body must contain a non-empty 'queries' array.",
            "bad_request"
          );
        }

        let isSql = false;
        for (let idx = 0; idx < queries.length; idx++) {
          const item = queries[idx];
          if (!item || typeof item !== "object" || Array.isArray(item)) {
            return deny(
              `POST /api/ds/query queries[${idx}] must be a JSON object.`,
              "bad_request"
            );
          }
          if (isSqlQueryItem(item)) {
            isSql = true;
            const sqlStrings = extractSqlStrings(item);
            if (!sqlStrings.length) {
              return deny(
                `SQL query in queries[${idx}] is missing a SQL statement.`,
                "forbidden"
              );
            }
            for (const sqlText of sqlStrings) {
              const check = validateReadOnlySql(sqlText);
              if (!check.ok) {
                return deny(
                  `Blocked SQL in queries[${idx}]: ${check.error}`,
                  "forbidden"
                );
              }
            }
          }
        }

        return {
          allowed: true,
          isWrite: false,
          isSql,
          tier: "READ",
          action: isSql ? "ds_query_sql" : "ds_query",
          target: isSql ? "DataSourceQuery (SQL)" : "DataSourceQuery",
        };
      }

      // L1: POST /api/annotations
      if (segs.length === 1 && segs[0] === "annotations") {
        const parsed = parseJsonObjectBody(rawBody, "POST /api/annotations");
        if (!parsed.ok) return deny(parsed.error, "bad_request");
        return {
          allowed: true,
          isWrite: true,
          tier: "L1",
          action: "create_annotation",
          target: parsed.doc.text
            ? `Annotation (${String(parsed.doc.text).slice(0, 60)})`
            : "Annotation",
        };
      }

      // L1: POST /api/alertmanager/grafana/api/v2/silences
      if (
        segs.length === 5 &&
        segs[0] === "alertmanager" &&
        segs[1] === "grafana" &&
        segs[2] === "api" &&
        segs[3] === "v2" &&
        segs[4] === "silences"
      ) {
        const parsed = parseJsonObjectBody(
          rawBody,
          "POST /api/alertmanager/grafana/api/v2/silences"
        );
        if (!parsed.ok) return deny(parsed.error, "bad_request");
        return {
          allowed: true,
          isWrite: true,
          tier: "L1",
          action: "create_silence",
          target: parsed.doc.comment
            ? `Silence (${String(parsed.doc.comment).slice(0, 60)})`
            : "Silence",
        };
      }

      // L2: POST /api/folders
      if (segs.length === 1 && segs[0] === "folders") {
        const parsed = parseJsonObjectBody(rawBody, "POST /api/folders");
        if (!parsed.ok) return deny(parsed.error, "bad_request");
        const title = String(parsed.doc.title || "").trim();
        if (!title) {
          return deny("POST /api/folders requires a non-empty 'title' field.", "bad_request");
        }
        return {
          allowed: true,
          isWrite: true,
          tier: "L2",
          action: "create_folder",
          target: `Folder/${title}`,
        };
      }

      // L2: POST /api/dashboards/db
      if (segs.length === 2 && segs[0] === "dashboards" && segs[1] === "db") {
        const parsed = parseJsonObjectBody(rawBody, "POST /api/dashboards/db");
        if (!parsed.ok) return deny(parsed.error, "bad_request");
        const dash = parsed.doc.dashboard;
        if (!dash || typeof dash !== "object" || Array.isArray(dash)) {
          return deny(
            "POST /api/dashboards/db requires a 'dashboard' JSON object.",
            "bad_request"
          );
        }
        const label = dash.uid || dash.title || "(new)";
        return {
          allowed: true,
          isWrite: true,
          tier: "L2",
          action: "dashboard_apply",
          target: `Dashboard/${label}`,
        };
      }

      // L3: POST /api/v1/provisioning/alert-rules
      if (
        segs.length === 3 &&
        segs[0] === "v1" &&
        segs[1] === "provisioning" &&
        segs[2] === "alert-rules"
      ) {
        const parsed = parseJsonObjectBody(
          rawBody,
          "POST /api/v1/provisioning/alert-rules"
        );
        if (!parsed.ok) return deny(parsed.error, "bad_request");
        const label = parsed.doc.title || parsed.doc.uid || "(new)";
        return {
          allowed: true,
          isWrite: true,
          tier: "L3",
          action: "alert_rule_create",
          target: `AlertRule/${label}`,
        };
      }

      return deny(`Endpoint POST /api/${segs.join("/")} is not permitted by browser proxy.`);
    }

    // ----------------------------------------- PUT
    if (method === "PUT") {
      // L3: PUT /api/v1/provisioning/alert-rules/<uid>
      if (
        segs.length === 4 &&
        segs[0] === "v1" &&
        segs[1] === "provisioning" &&
        segs[2] === "alert-rules"
      ) {
        const parsed = parseJsonObjectBody(
          rawBody,
          `PUT /api/v1/provisioning/alert-rules/${segs[3]}`
        );
        if (!parsed.ok) return deny(parsed.error, "bad_request");
        return {
          allowed: true,
          isWrite: true,
          tier: "L3",
          action: "alert_rule_update",
          target: `AlertRule/${segs[3]}`,
        };
      }

      return deny(`Endpoint PUT /api/${segs.join("/")} is not permitted by browser proxy.`);
    }

    // ----------------------------------------- DELETE
    if (method === "DELETE") {
      // L1: DELETE /api/alertmanager/grafana/api/v2/silence/<id>
      if (
        segs.length === 6 &&
        segs[0] === "alertmanager" &&
        segs[1] === "grafana" &&
        segs[2] === "api" &&
        segs[3] === "v2" &&
        segs[4] === "silence"
      ) {
        return {
          allowed: true,
          isWrite: true,
          tier: "L1",
          action: "expire_silence",
          target: `Silence/${segs[5]}`,
        };
      }

      // L2: DELETE /api/dashboards/uid/<uid>
      if (segs.length === 3 && segs[0] === "dashboards" && segs[1] === "uid") {
        return {
          allowed: true,
          isWrite: true,
          tier: "L2",
          action: "dashboard_delete",
          target: `Dashboard/${segs[2]}`,
        };
      }

      // L3: DELETE /api/v1/provisioning/alert-rules/<uid>
      if (
        segs.length === 4 &&
        segs[0] === "v1" &&
        segs[1] === "provisioning" &&
        segs[2] === "alert-rules"
      ) {
        return {
          allowed: true,
          isWrite: true,
          tier: "L3",
          action: "alert_rule_delete",
          target: `AlertRule/${segs[3]}`,
        };
      }

      return deny(`Endpoint DELETE /api/${segs.join("/")} is permanently forbidden by browser proxy.`);
    }

    return deny(`HTTP method ${method} is not permitted.`);
  }

  function evaluateRequest({
    instance,
    method,
    path,
    params,
    body,
    policy,
    nowMs = Date.now(),
  }) {
    const eff = normalizePolicy(policy, nowMs);

    // 1. Global pause switch
    if (!eff.enabled) {
      return deny(
        "Chrome proxy extension is currently paused. Click the grafana-connector extension icon in Chrome to enable access."
      );
    }

    // 2. Non-empty instance name & per-instance enabled switch
    const instName = String(instance || "").trim();
    if (!instName) {
      return deny("Request must specify a Grafana instance name.", "bad_request");
    }
    const instSettings = getInstanceSettings(eff, instName);
    if (!instSettings.enabled) {
      return deny(
        `Grafana instance '${instName}' is disabled in the Chrome proxy extension. Enable it in the grafana-connector popup to allow requests.`
      );
    }

    // 3. Method & path validation
    const upperMethod = String(method || "").trim().toUpperCase();
    if (!ALLOWED_METHODS.has(upperMethod)) {
      return deny(`HTTP method '${method}' is not allowed.`, "bad_request");
    }

    const parsedPath = parseAndValidatePath(path, params);
    if (!parsedPath.ok) {
      return deny(parsedPath.error, parsedPath.errorKind);
    }

    // 4. Route classification & SQL guardrail
    const route = classifyRoute(upperMethod, parsedPath.segments, parsedPath.query, body);
    if (!route.allowed) {
      return route;
    }

    if (route.isSql && !instSettings.allowSql) {
      return deny(
        `SQL queries are disabled for Grafana instance '${instName}' by Chrome extension policy. Enable the SQL toggle in the grafana-connector extension popup to allow read-only SQL.`
      );
    }

    const instanceProtected = isInstanceProtected(instName, eff.protectedInstances);

    // 5. Read-only requests
    if (!route.isWrite) {
      return {
        ...route,
        allowed: true,
        instance: instName,
        method: upperMethod,
        canonicalUrlPath: parsedPath.canonicalUrlPath,
        instanceProtected,
        requiresApproval: false,
        effectivePolicy: eff,
      };
    }

    // 6. Write policy enforcement
    if (eff.accessMode === "read_only") {
      const reason = eff.leaseExpired
        ? "Temporary write lease expired and reverted to Read-Only mode."
        : "Browser extension is in Read-Only mode.";
      return deny(
        `Blocked by Chrome extension policy: ${reason} Click the grafana-connector extension icon in Chrome to enable write access for '${instName}'.`
      );
    }

    if (eff.accessMode === "selected_instances") {
      if (!eff.writableInstances.includes(instName)) {
        const allowedList = eff.writableInstances.length
          ? eff.writableInstances.join(", ")
          : "(none)";
        return deny(
          `Write access to Grafana instance '${instName}' is blocked by Chrome extension policy (allowed instances: ${allowedList}). Click the grafana-connector extension icon to grant write access to '${instName}'.`
        );
      }
    }

    const requiresApproval =
      eff.approvalMode === "all_writes" ||
      instanceProtected ||
      route.tier === "L3" ||
      route.action === "dashboard_apply" ||
      route.action === "dashboard_delete";

    return {
      ...route,
      allowed: true,
      instance: instName,
      method: upperMethod,
      canonicalUrlPath: parsedPath.canonicalUrlPath,
      instanceProtected,
      requiresApproval,
      effectivePolicy: eff,
    };
  }

  const exported = {
    DEFAULT_PROTECTED_INSTANCES,
    DEFAULT_INSTANCE_SETTINGS,
    DEFAULT_POLICY,
    isInstanceProtected,
    normalizePolicy,
    parseAndValidatePath,
    validateReadOnlySql,
    evaluateRequest,
  };

  if (typeof module !== "undefined" && module.exports) {
    module.exports = exported;
  }
  root.GrafanaProxyPolicy = exported;
})(typeof globalThis !== "undefined" ? globalThis : this);
