"use client";

import { useEffect, useState } from "react";

// A section is one paragraph (a string) or richer content, such as How it works with its parts and button.
export type HomeCard = { id: string; title: string; text: string; detail: React.ReactNode };

// Home's cards lead to their sections further down (REQ-593, amended 2026-11-08): the whole
// card is a link; clicking it scrolls to the card's own section. The sections are visible from
// the start; nothing is hidden until a click.
export default function HomeCards({ cards }: { cards: HomeCard[] }) {
  const [target, setTarget] = useState<{ id: string; at: number } | null>(null);

  // Scroll to the card's section.
  useEffect(() => {
    if (target) document.getElementById(target.id)?.scrollIntoView({ behavior: "smooth", block: "start" });
  }, [target]);

  return (
    <div className="home-cards open">
      <section className="site-wrap features" aria-label="What TestRobin does">
        {cards.map((c) => (
          <a
            key={c.id}
            href={`#${c.id}`}
            className="feature feature-link"
            onClick={(e) => {
              e.preventDefault();
              setTarget({ id: c.id, at: Date.now() });
            }}
          >
            <h2 className="feature-title">{c.title}</h2>
            <p className="feature-text">{c.text}</p>
            <span className="feature-overlay" aria-hidden="true">
              <span className="feature-overlay-text">Click to read the section &rarr;</span>
            </span>
          </a>
        ))}
      </section>
      <div className="home-details">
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
