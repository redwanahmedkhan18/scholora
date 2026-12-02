import type { Metadata } from "next";

/**
 * The confirmation token arrives in the page URL. Until the page strips it (and for any subresource
 * that loads before then), no Referer must carry it to a third party. `no-referrer` on this route only
 * guarantees that.
 */
export const metadata: Metadata = {
  referrer: "no-referrer",
  robots: { index: false, follow: false },
};

export default function VerifyEmailLayout({ children }: { children: React.ReactNode }) {
  return children;
}
