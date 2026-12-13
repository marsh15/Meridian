"use client";

import { useQuery } from "@tanstack/react-query";
import { api } from "@/lib/api";

/* Whether the LLM behind the brief/explain panels is configured
   (GET /api/intel/status → { llmConfigured }). Any failure, and the loading
   state, count as "not configured": the AI panels stay hidden rather than
   offering buttons that answer 503. */
export function useIntelStatus(): boolean {
  const { data } = useQuery({
    queryKey: ["intel-status"],
    queryFn: () => api.intelStatus(),
    retry: false,
    staleTime: 60_000,
  });
  return data?.llmConfigured === true;
}
