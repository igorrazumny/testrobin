import type { Metadata } from "next";

// REQ-593: each public page has its own title, description, Open Graph tags and a
// canonical address on testrobin.ai (paths resolve against metadataBase in the root
// layout). A page's openGraph replaces the layout's whole object, so siteName and
// type are set here again.
export function pageMetadata(path: string, title: string, description: string): Metadata {
  return {
    title,
    description,
    alternates: { canonical: path },
    openGraph: { title, description, url: path, siteName: "TestRobin", type: "website" },
  };
}
