"use client";

import { useEffect, useState } from "react";

// The app's state next to Log in (REQ-593; REQ-594 clause 1). It comes from the
// app's status endpoint (the contract: GET answers {"state", "since",
// "expected_seconds"} with no-store and CORS for this site); reading it never wakes
// the app. An error, a timeout or an unknown state shows nothing. The architecture
// page shows the same next to "Launch TestRobin" (public/architecture/app.js).
// The labels are placeholders until the final wording is written.
const STATUS_URL = "https://app.testrobin.ai/_wake/status";
const LABELS: Record<string, string> = {
  asleep: "App asleep",
  waking: "App waking up",
  awake: "App awake",
  "going-to-sleep": "App going to sleep",
};
const DOT: Record<string, string> = {
  asleep: "#9aa3b2",
  waking: "#e75a1e",
  awake: "#1f9d55",
  "going-to-sleep": "#e75a1e",
};
const READ_EVERY_MS = 30_000;
const TIMEOUT_MS = 5_000;

async function readState(): Promise<string | null> {
  try {
    const res = await fetch(STATUS_URL, { signal: AbortSignal.timeout(TIMEOUT_MS) });
    if (!res.ok) return null;
    const state = (await res.json())?.state;
    // A string check first: a key lookup would turn ["awake"] into "awake".
    return typeof state === "string" && Object.prototype.hasOwnProperty.call(LABELS, state) ? state : null;
  } catch {
    return null;
  }
}

export default function AppState() {
  const [state, setState] = useState<string | null>(null);

  useEffect(() => {
    let mounted = true;
    const update = () => readState().then((s) => mounted && setState(s));
    update();
    // Re-read while the page is in view, so a visitor who stays sees the change.
    const timer = setInterval(() => document.visibilityState === "visible" && update(), READ_EVERY_MS);
    return () => {
      mounted = false;
      clearInterval(timer);
    };
  }, []);

  if (!state) return null;
  return (
    <span role="status" className="flex items-center gap-1.5 whitespace-nowrap text-[13px] text-[#555555]">
      <span aria-hidden="true" className="h-2 w-2 rounded-full" style={{ background: DOT[state] }} />
      {LABELS[state]}
    </span>
  );
}
