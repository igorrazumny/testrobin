import type { Metadata } from "next";

// Title, description and Open Graph come from the root layout, which holds the
// home page's own (REQ-593); the canonical address is set here so that the
// not-found page, which also uses the layout's, gets none.
export const metadata: Metadata = { alternates: { canonical: "/" } };

export default function Home() {
  return (
    <main className="mx-auto max-w-[1120px] px-6">
      <section className="pt-20 pb-14">
        <h1 className="text-[34px] leading-[1.2] font-bold text-[#000055] max-w-[820px]">
          Write a test in plain English. An AI agent runs it in a real browser —
          and hands you the evidence.
        </h1>
        <p className="mt-5 text-[19px] leading-[1.55] text-[#555555] max-w-[760px]">
          TestRobin is an AI test-execution engine. An autonomous agent drives a real
          browser based on vision only — locating elements by looking at the rendered
          screen, never by CSS or XPath selectors — and produces a step-by-step,
          tamper-evident evidence report as a PDF.
        </p>
        <div className="mt-8 flex gap-4">
          <a
            href="/documentation/"
            className="px-5 py-3 rounded-xl border border-black/10 text-[19px] text-[#555555] transition-all hover:bg-[#e75a1e] hover:border-[#e75a1e] hover:text-white hover:shadow-lg"
          >
            See the architecture &rarr;
          </a>
          <a
            href="https://app.testrobin.ai"
            className="px-5 py-3 rounded-xl border border-black/10 text-[19px] text-[#555555] transition-all hover:bg-[#e75a1e] hover:border-[#e75a1e] hover:text-white hover:shadow-lg"
          >
            Log in
          </a>
        </div>
      </section>

      <section className="pb-24 grid gap-5 md:grid-cols-3">
        {[
          {
            t: "Vision-only execution",
            d: "The agent locates elements exclusively by looking at the screen. UI refactors that rename classes or reshuffle markup are far less likely to break a test.",
          },
          {
            t: "Plain English in, qualified report out",
            d: "Tests are written in natural language, compiled into structured steps, and executed in a two-phase loop — no step advances until it is verified.",
          },
          {
            t: "Evidence built for regulated teams",
            d: "Every run produces a tamper-evident, SHA-256-sealed step-by-step evidence record aligned to ALCOA+ — the record and the live view are the same data.",
          },
        ].map((c) => (
          <div
            key={c.t}
            className="rounded-xl border border-[#e0e2e8] bg-white p-6 transition-all hover:-translate-y-0.5 hover:shadow-[0_6px_20px_rgba(0,0,0,.06)] hover:border-[#e75a1e]"
          >
            <h2 className="text-[20px] font-bold text-[#1a1a2e]">{c.t}</h2>
            <p className="mt-3 text-[16.5px] leading-[1.55] text-[#555555]">{c.d}</p>
          </div>
        ))}
      </section>
    </main>
  );
}
