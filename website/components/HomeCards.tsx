"use client";

import { useEffect, useState } from "react";

// A section is one paragraph (a string) or richer content, such as How it works with its parts and button.
export type HomeCard = { id: string; icon: React.ReactNode; title: string; text: string; detail: React.ReactNode };

// Home's cards open their sections further down, as the architecture page's top cards do
// (REQ-593, second amendment of 2026-11-05): the whole card is a link; clicking it shows the
// sections and scrolls to the card's own. The sections are in the page from the start, hidden.
export default function HomeCards({ cards }: { cards: HomeCard[] }) {
  const [open, setOpen] = useState(false);
  const [target, setTarget] = useState<{ id: string; at: number } | null>(null);

  // Scroll once the sections are shown, so the target has its place on the page.
  useEffect(() => {
    if (target) document.getElementById(target.id)?.scrollIntoView({ behavior: "smooth", block: "start" });
  }, [target]);

  return (
    <div className={open ? "home-cards open" : "home-cards"}>
      <section className="site-wrap features" aria-label="What TestRobin does">
        {cards.map((c) => (
          <a
            key={c.id}
            href={`#${c.id}`}
            className="feature feature-link"
            onClick={(e) => {
              e.preventDefault();
              setOpen(true);
              setTarget({ id: c.id, at: Date.now() });
            }}
          >
            {c.icon}
            <h2 className="feature-title">{c.title}</h2>
            <p className="feature-text">{c.text}</p>
            <span className="feature-overlay" aria-hidden="true">
              <span className="feature-overlay-text">Click to read the section &rarr;</span>
            </span>
          </a>
        ))}
      </section>
      <div className="home-details" hidden={!open}>
        {cards.map((c) => (
          <section key={c.id} id={c.id} className="site-wrap home-detail">
            <h2>{c.title}</h2>
            {typeof c.detail === "string" ? <p>{c.detail}</p> : c.detail}
          </section>
        ))}
      </div>
    </div>
  );
}
