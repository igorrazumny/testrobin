import type { Metadata } from "next";

// Title, description and Open Graph come from the root layout, which holds the
// home page's own (REQ-593); the canonical address is set here so that the
// not-found page, which also uses the layout's, gets none.
export const metadata: Metadata = { alternates: { canonical: "/" } };

// Icons in the style of the architecture page's cards (24-px line icons).
const icon = (paths: React.ReactNode) => (
  <span className="pd-card-icon">
    <svg width="22" height="22" viewBox="0 0 24 24" fill="none" stroke="currentColor" strokeWidth="1.75" strokeLinecap="round" strokeLinejoin="round" aria-hidden="true">
      {paths}
    </svg>
  </span>
);

const features = [
  {
    icon: icon(<><circle cx="12" cy="12" r="7" /><path d="M12 2v3M12 19v3M2 12h3M19 12h3" /><circle cx="12" cy="12" r="2" /></>),
    title: "Vision-only execution",
    text: "The agent locates elements exclusively by looking at the screen. UI refactors that rename classes or reshuffle markup are far less likely to break a test.",
  },
  {
    icon: icon(<><rect x="3" y="4" width="18" height="16" rx="2" /><path d="m7 9 3 3-3 3" /><path d="M13 15h4" /></>),
    title: "Plain English in, qualified report out",
    text: "Tests are written in natural language, compiled into structured steps, and executed in a two-phase loop — no step advances until it is verified.",
  },
  {
    icon: icon(<><path d="M14 3H7a2 2 0 0 0-2 2v14a2 2 0 0 0 2 2h10a2 2 0 0 0 2-2V8z" /><path d="M14 3v5h5" /><path d="m9 14 2 2 4-4" /></>),
    title: "Evidence built for regulated teams",
    text: "Every run produces a tamper-evident, SHA-256-sealed step-by-step evidence record aligned to ALCOA+ — the record and the live view are the same data.",
  },
];

// The hero is built like 9robots.ai's (REQ-593, Look clause; styles in app/site.css).
export default function Home() {
  return (
    <main>
      <section className="hero">
        <div className="hero-wash" aria-hidden="true" />
        <div className="site-wrap hero-body">
          <h1 className="hero-title">
            <span className="hero-title-first">Write a test in plain English.</span>{" "}
            <span className="hero-title-rest">An AI agent runs it in a real browser — and hands you the evidence.</span>
          </h1>
          <p className="hero-text">
            TestRobin is an AI test-execution engine. An autonomous agent drives a real
            browser based on vision only — locating elements by looking at the rendered
            screen, never by CSS or XPath selectors — and produces a step-by-step,
            tamper-evident evidence report as a PDF.
          </p>
          <div className="cta">
            <a href="/architecture/" className="button">
              See the architecture &rarr;
            </a>
            <a href="https://app.testrobin.ai" className="button">
              Log in
            </a>
          </div>
        </div>
      </section>

      <section className="site-wrap features">
        {features.map((f) => (
          <div key={f.title} className="feature">
            {f.icon}
            <h2 className="feature-title">{f.title}</h2>
            <p className="feature-text">{f.text}</p>
          </div>
        ))}
      </section>
    </main>
  );
}
