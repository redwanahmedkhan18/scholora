import type { Metadata } from "next";
import { CoverageDashboard } from "@/components/admin/coverage";

export const metadata: Metadata = { title: "Destination coverage", robots: { index: false, follow: false } };

export default function Page() {
  return <CoverageDashboard />;
}
