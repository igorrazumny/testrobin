import { pageMetadata } from "@/app/seo";

export const metadata = pageMetadata(
  "/documentation/",
  "Documentation — TestRobin",
  "TestRobin architecture: a vision-only AI agent, plain-English test compilation, and tamper-evident GxP evidence — on AWS.",
);

// Documentation currently serves the architecture reference directly (REQ-593);
// this route exists so /documentation is a stable URL as docs grow beyond it.
// The reference is one card in the style of the architecture page's own cards
// (REQ-593, Look clause); more documents join the grid as they are written.
export default function Documentation() {
  return (
    <main>
      <div className="site-wrap page">
        <h1 className="page-title">Documentation</h1>
        <p className="page-lead">The architecture reference is the heart of the documentation today.</p>
        <div className="pd-cards">
          <a href="/architecture/" className="pd-card">
            <span className="pd-card-icon">
              <svg width="22" height="22" viewBox="0 0 24 24" fill="none" stroke="currentColor" strokeWidth="1.75" strokeLinecap="round" strokeLinejoin="round" aria-hidden="true">
                <rect x="3" y="3" width="7" height="7" rx="1.5" />
                <rect x="14" y="3" width="7" height="7" rx="1.5" />
                <rect x="8.5" y="14" width="7" height="7" rx="1.5" />
                <path d="M6.5 10v2h11v-2M12 12v2" />
              </svg>
            </span>
            <div className="pd-card-body">
              <h2 className="pd-card-title">Architecture reference</h2>
              <p className="doc-card-text">The high-level picture, the detailed topology, and how the pieces connect.</p>
              <span className="doc-card-more">Open the architecture reference &rarr;</span>
            </div>
          </a>
        </div>
      </div>
    </main>
  );
}
