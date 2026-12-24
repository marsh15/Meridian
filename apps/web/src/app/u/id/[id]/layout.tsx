import type { ReactNode } from "react";
import { profileMeta } from "@/lib/profileMeta";

export async function generateMetadata({ params }: { params: Promise<{ id: string }> }) {
  const { id } = await params;
  return profileMeta(`/api/users/id/${encodeURIComponent(id)}`);
}

export default function Layout({ children }: { children: ReactNode }) {
  return children;
}
