import type { Metadata } from "next";

export const metadata: Metadata = { title: "Page not found — TestRobin" };

// REQ-593, third amendment of 2026-11-06: a mistyped address shows the site's own not-found page, in the
// site's look like glasshood.ai's. The layout puts the masthead and the footer around it; replacing Next's
// default page also drops that page's own styles, which turned it black in dark mode.
export default function NotFound() {
  return (
    <main>
      <div className="site-wrap page">
        <h1 className="page-title">Page not found</h1>
        <p className="page-lead">
          There is no page at this address. <a href="/">Go to the home page</a>.
        </p>
      </div>
    </main>
  );
}
