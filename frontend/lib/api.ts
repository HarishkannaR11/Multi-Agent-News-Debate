const API_URL = process.env.NEXT_PUBLIC_API_URL ?? "http://localhost:8000";
const WS_URL = process.env.NEXT_PUBLIC_WS_URL ?? "ws://localhost:8000";

export type Debate = {
  id: string;
  date: string;
  topic: string;
  sources?: { url: string; publisher: string }[];
  news_context: string;
  verdict: string;
  arguments: Record<string, string>;
  rebuttals: Record<string, string>;
  bias_scores: Record<string, number>;
  status: string;
};

export type OpinionResponse = {
  user_opinion: string;
  agent_response: string;
  followup: string;
  mode: "AGREE" | "CHALLENGE" | "EXPAND";
  timestamp: string;
};

export async function fetchDebates(): Promise<Pick<Debate, "id" | "date" | "topic" | "verdict">[]> {
  const res = await fetch(`${API_URL}/api/debates`);
  if (!res.ok) throw new Error("Failed to load debates");
  return res.json();
}

export async function fetchDebate(id: string): Promise<Debate> {
  const res = await fetch(`${API_URL}/api/debate/${id}`);
  if (!res.ok) throw new Error("Failed to load debate");
  return res.json();
}

export async function submitOpinion(
  debateId: string,
  opinion: string
): Promise<OpinionResponse> {
  const res = await fetch(`${API_URL}/api/opinion/${debateId}`, {
    credentials: "include",
    method: "POST",
    headers: { "Content-Type": "application/json" },
    body: JSON.stringify({ opinion }),
  });
  if (!res.ok) throw new Error(res.status === 429 ? "Please wait a minute before trying again." : res.status === 422 ? "Please revise your opinion." : "Analyst unavailable. Try again later.");
  return res.json();
}

export function watchEdition(onEvent: (event: Debate) => void): WebSocket {
  const ws = new WebSocket(`${WS_URL}/ws/debate/today`);
  ws.onmessage = (message) => onEvent(JSON.parse(message.data));
  return ws;
}
