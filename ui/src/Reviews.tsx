import { useEffect, useRef, useState } from "react";
import "./styles/reviews.css";

type Stage = { name: string; status: string; outcome: string };
type Check = {
  id: string;
  title: string;
  status: string;
  severity: string;
  explanation: string;
  evidence: { source: string; detail: string }[];
};
type Finding = {
  id: string;
  title: string;
  severity: string;
  path: string;
  line: number;
  side?: "head" | "base";
  explanation: string;
  recommendation: string;
};
type Report = {
  summary: string;
  refs: { head: string };
  mr_url: string;
  walkthrough: string[];
  findings: Finding[];
  checks: Check[];
  limitations: string[];
  superseded: boolean;
};
type Run = {
  id: string;
  project: number;
  iid: number;
  status: string;
  created_at: string;
  stages: Stage[];
  error: string | null;
  report?: Report | null;
};

export default function Reviews() {
  const [runs, setRuns] = useState<Run[]>([]);
  const [selected, setSelected] = useState("");
  const [detail, setDetail] = useState<Run | null>(null);
  const [token, setToken] = useState("");
  const [error, setError] = useState("");
  const [refresh, setRefresh] = useState(0);
  const [cancelling, setCancelling] = useState(false);
  const [reportText, setReportText] = useState("");
  const selectedRef = useRef(selected);
  selectedRef.current = selected;
  const headers: Record<string, string> = token
    ? { Authorization: `Bearer ${token}` }
    : {};

  useEffect(() => {
    let controller: AbortController | undefined;
    let stopped = false;
    let timer: ReturnType<typeof setTimeout>;
    const load = async () => {
      controller = new AbortController();
      try {
        const response = await fetch("/api/reviews", {
          headers: token ? { Authorization: `Bearer ${token}` } : {},
          signal: controller.signal,
        });
        if (!response.ok)
          throw new Error(
            response.status === 401
              ? "Enter the service access token to view reviews."
              : "Review service is unavailable.",
          );
        const body = await response.json();
        if (!stopped) {
          setRuns(body.runs);
          setError("");
        }
      } catch (e) {
        if (!stopped && !(e instanceof DOMException && e.name === "AbortError"))
          setError(e instanceof Error ? e.message : "Could not load reviews.");
      } finally {
        if (!stopped) timer = setTimeout(load, 5000);
      }
    };
    void load();
    return () => {
      stopped = true;
      controller?.abort();
      clearTimeout(timer);
    };
  }, [token, refresh]);

  useEffect(() => {
    setDetail(null);
    setReportText("");
    if (!selected) return;
    let controller: AbortController | undefined;
    let stopped = false;
    let timer: ReturnType<typeof setTimeout>;
    const load = async () => {
      controller = new AbortController();
      try {
        const response = await fetch(`/api/reviews/${selected}`, {
          headers: token ? { Authorization: `Bearer ${token}` } : {},
          signal: controller.signal,
        });
        if (!response.ok) throw new Error("Could not load this review.");
        const body: Run = await response.json();
        if (!stopped) setDetail(body);
        if (
          !stopped &&
          ["queued", "running", "publishing"].includes(body.status)
        )
          timer = setTimeout(load, 3000);
      } catch (e) {
        if (!stopped && !(e instanceof DOMException && e.name === "AbortError"))
          setError(e instanceof Error ? e.message : "Could not load review.");
      }
    };
    void load();
    return () => {
      stopped = true;
      controller?.abort();
      clearTimeout(timer);
    };
  }, [selected, token, refresh]);

  async function cancel() {
    setCancelling(true);
    try {
      const response = await fetch(`/api/reviews/${selected}/cancel`, {
        method: "POST",
        headers,
      });
      if (!response.ok) throw new Error("Cancellation could not be requested.");
      setRefresh((v) => v + 1);
    } catch (e) {
      setError(e instanceof Error ? e.message : "Cancellation failed.");
    } finally {
      setCancelling(false);
    }
  }

  async function showMarkdown() {
    const runId = selected;
    try {
      const response = await fetch(`/api/reviews/${runId}/report`, { headers });
      if (!response.ok) throw new Error("Report is not available yet.");
      const text = await response.text();
      if (selectedRef.current === runId) setReportText(text);
    } catch (e) {
      setError(e instanceof Error ? e.message : "Could not load report.");
    }
  }

  const report = detail?.report;
  return (
    <main className="reviews-shell">
      <header className="reviews-header">
        <div>
          <div className="reviews-eyebrow">GITBARD / REVIEW OPERATIONS</div>
          <h1>Evidence before opinion.</h1>
          <p>
            Run <code>/review</code> on a merge request. Follow the work here.
          </p>
        </div>
        <label className="reviews-access">
          Service access token{" "}
          <input
            type="password"
            autoComplete="off"
            placeholder="Only if configured"
            value={token}
            onChange={(e) => setToken(e.target.value)}
          />
        </label>
      </header>
      <div className="reviews-migration">
        <span>Migration in progress</span>
        <code>/review</code> new workflow <span aria-hidden="true">·</span>
        <code>/oc_deepreview</code> legacy reviewer{" "}
        <span aria-hidden="true">·</span> Jira disabled
      </div>
      {error && (
        <p role="alert" className="reviews-error">
          {error}
        </p>
      )}
      <div className="reviews-layout">
        <aside className="reviews-history">
          <div className="reviews-section-label">
            Recent runs{" "}
            <button onClick={() => setRefresh((v) => v + 1)}>Refresh</button>
          </div>
          {!runs.length && (
            <p className="reviews-empty">
              No reviews yet. Results appear here when a merge request requests{" "}
              <code>/review</code>.
            </p>
          )}
          {runs.map((run) => (
            <button
              className={`reviews-run ${selected === run.id ? "selected" : ""}`}
              key={run.id}
              onClick={() => setSelected(run.id)}
              aria-pressed={selected === run.id}
            >
              <span className="reviews-run-top">
                Project {run.project} <strong>!{run.iid}</strong>
              </span>
              <span className={`reviews-status status-${run.status}`}>
                {run.status}
              </span>
              <time>{new Date(run.created_at).toLocaleString()}</time>
              <code>{run.id.slice(0, 12)}</code>
            </button>
          ))}
        </aside>
        <section className="reviews-detail" aria-live="polite">
          {!selected ? (
            <div className="reviews-welcome">
              <span className="reviews-big-mark">↳</span>
              <h2>Select a review.</h2>
              <p>
                Every run keeps its stages, evidence checks, and conclusions
                together. Repository rules live in <code>.gitbard/</code>.
              </p>
            </div>
          ) : !detail ? (
            <p>Loading review…</p>
          ) : (
            <>
              <div className="reviews-detail-heading">
                <div className="reviews-section-label">
                  Project {detail.project} / Merge request !{detail.iid}
                </div>
                <span className={`reviews-status status-${detail.status}`}>
                  {detail.status}
                </span>
              </div>
              {detail.error && <p className="reviews-error">{detail.error}</p>}
              {report && (
                <>
                  <h2>{report.summary}</h2>
                  <p className="reviews-revision">
                    <a href={report.mr_url} target="_blank" rel="noreferrer">
                      Open merge request ↗
                    </a>{" "}
                    · Commit <code>{report.refs.head.slice(0, 12)}</code>
                  </p>
                  {report.superseded && (
                    <p className="reviews-error">
                      New commits arrived during review. Run /review again for
                      the latest revision.
                    </p>
                  )}
                </>
              )}
              <div className="reviews-section-label">Execution</div>
              <ol className="reviews-stages">
                {detail.stages.map((stage) => (
                  <li key={stage.name}>
                    <span
                      className={`reviews-stage-dot status-${stage.status}`}
                    />
                    <div>
                      <strong>{stage.name}</strong>
                      <p>{stage.outcome || stage.status}</p>
                    </div>
                    <span>{stage.status}</span>
                  </li>
                ))}
              </ol>
              {!detail.stages.length && <p>Waiting for the review worker.</p>}
              {["queued", "running"].includes(detail.status) && (
                <button
                  className="reviews-action"
                  disabled={cancelling}
                  onClick={() => void cancel()}
                >
                  {cancelling ? "Requesting…" : "Cancel review"}
                </button>
              )}
              {report && (
                <>
                  <div className="reviews-section-label">Verified findings</div>
                  {!report.findings.length && (
                    <p>
                      No verified code findings. See policy checks and
                      limitations before drawing conclusions.
                    </p>
                  )}
                  {report.findings.map((f) => (
                    <article className="reviews-finding" key={f.id}>
                      <div className="reviews-section-label">
                        {f.severity} · {f.path}:{f.line}
                        {f.side === "base" ? " (base revision)" : ""}
                      </div>
                      <h3>{f.title}</h3>
                      <p>{f.explanation}</p>
                      <p>
                        <strong>Suggested fix:</strong> {f.recommendation}
                      </p>
                    </article>
                  ))}
                  <div className="reviews-section-label">
                    Requirements & policy
                  </div>
                  <div className="reviews-checks">
                    {report.checks.map((check) => (
                      <details key={check.id}>
                        <summary>
                          <strong>{check.title}</strong>
                          <span
                            className={`reviews-status status-${check.status.toLowerCase().replace(/ /g, "-")}`}
                          >
                            {check.status}
                          </span>
                        </summary>
                        <p>{check.explanation}</p>
                        <ul>
                          {check.evidence.map((e, i) => (
                            <li key={i}>
                              <code>{e.source}</code> — {e.detail}
                            </li>
                          ))}
                        </ul>
                      </details>
                    ))}
                  </div>
                  {!!report.limitations.length && (
                    <>
                      <div className="reviews-section-label">
                        Coverage & limitations
                      </div>
                      <ul className="reviews-limitations">
                        {report.limitations.map((item, i) => (
                          <li key={i}>{item}</li>
                        ))}
                      </ul>
                    </>
                  )}
                  <details className="reviews-walkthrough">
                    <summary>Change walkthrough</summary>
                    <ul>
                      {report.walkthrough.map((item, i) => (
                        <li key={i}>{item}</li>
                      ))}
                    </ul>
                  </details>
                </>
              )}
              <button
                className="reviews-action"
                onClick={() => void showMarkdown()}
              >
                Read GitLab report Markdown
              </button>
              {reportText && (
                <pre className="reviews-markdown">{reportText}</pre>
              )}
            </>
          )}
        </section>
      </div>
    </main>
  );
}
