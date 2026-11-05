import type { Metadata } from "next";

// REQ-593, amended 2026-11-05: until there is more documentation than the architecture
// reference, the site has no Documentation page. An older link to /documentation/ opens
// the architecture reference; this page is not indexed and is not in the sitemap. When
// there is more documentation, the Documentation page comes back here.
export const metadata: Metadata = {
  title: "Architecture — TestRobin",
  robots: { index: false, follow: true },
  alternates: { canonical: "https://testrobin.ai/architecture/" },
};

export default function Documentation() {
  return (
    <main>
      {/* React places this tag in the document head. */}
      <meta httpEquiv="refresh" content="0; url=/architecture/" />
      <div className="site-wrap page">
        <p className="page-lead">
          <a href="/architecture/">Open the architecture reference &rarr;</a>
        </p>
      </div>
    </main>
  );
}
