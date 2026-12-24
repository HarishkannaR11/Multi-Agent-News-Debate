"use client";

import { useEffect, useState } from "react";
import { fetchDebate, watchEdition, type Debate } from "@/lib/api";
import { AgentCard } from "./AgentCard";
import { OpinionBox } from "./OpinionBox";
import { VerdictPanel } from "./VerdictPanel";

const messages: Record<string, string> = {
  pending: "Today's edition has not been published yet.",
  fetching: "Collecting news reports...",
  debating: "The analysts are preparing their arguments...",
  rebuttal: "The moderator is reviewing the rebuttals...",
  failed: "Today's edition could not be prepared.",
  error: "This debate is unavailable. Check the archive or try again.",
  loading: "Loading debate...",
};

export function DebateStream({ debateId }: { debateId: string }) {
  const [item, setItem] = useState<Debate>();
  const [status, setStatus] = useState("loading");
  const [attempt, retry] = useState(0);

  useEffect(() => {
    let active = true;
    let finished = false;
    setItem(undefined);
    setStatus("loading");
    function receive(data: Debate) {
      if (!active) return;
      finished = ["pending", "failed", "done"].includes(data.status);
      setStatus(data.status);
      if (data.id) setItem(data);
    }
    function fail() {
      if (active && !finished) setStatus("error");
    }
    if (debateId !== "today") {
      fetchDebate(debateId).then(receive).catch(fail);
      return () => { active = false; };
    }
    const ws = watchEdition(receive);
    ws.onclose = () => {
      if (active && !finished) fetchDebate("today").then(receive).catch(fail);
    };
    return () => { active = false; ws.close(); };
  }, [debateId, attempt]);

  if (!item) return <section className="py-12 text-center" role="status">
    <p>{messages[status] ?? messages.error}</p>
    <button className="mt-5 underline" onClick={() => retry(n => n + 1)}>Refresh</button>
  </section>;

  return (
    <article className="fade-in">
      <p className="text-xs uppercase tracking-widest text-muted">{item.date} / AI analysis</p>
      <h2 className="mt-4 font-serif text-3xl font-bold leading-tight md:text-5xl">{item.topic}</h2>
      <nav aria-label="Reporting sources" className="my-6 flex flex-wrap gap-4 text-sm">
        {item.sources?.map(({url, publisher}, i) => /^https?:\/\//i.test(url) &&
          <a key={url} className="underline underline-offset-4" href={url} target="_blank" rel="noopener noreferrer">[{i + 1}] {publisher}</a>)}
      </nav>
      <p className="mb-6 text-sm text-muted">These simulated viewpoints may contain errors. Check factual claims against the original reporting.</p>
      <div className="mb-10 grid gap-5 md:grid-cols-2">
        {["left", "right", "economist", "geopolitical", "devil"].map(persona => (
          <div key={persona} className={persona === "devil" ? "md:col-span-2" : ""}>
            <AgentCard persona={persona} argument={item.arguments[persona]} rebuttal={item.rebuttals[persona]} />
          </div>
        ))}
      </div>
      <VerdictPanel verdict={item.verdict} biasScores={item.bias_scores} />
      <OpinionBox key={item.id} debateId={item.id} />
    </article>
  );
}
