import type { MetadataRoute } from "next";

export const dynamic = "force-static";

export default function sitemap(): MetadataRoute.Sitemap {
  const base = "https://testrobin.ai";
  return ["/", "/documentation/", "/contact/", "/architecture/", "/privacy/"].map((p) => ({
    url: `${base}${p}`,
    changeFrequency: "monthly",
    priority: p === "/" ? 1 : 0.7,
  }));
}
