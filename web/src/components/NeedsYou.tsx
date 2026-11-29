import { useQuery } from "@tanstack/react-query";
import { api, unwrap } from "../api/client";

/**
 * What every live product (or one product) is waiting for, most urgent first: the engine decides
 * (`GET /api/attention`, `attention.pending_actions`); pages only show it. Home lists it first; the
 * product page shows the one primary action from `ProductOverview.next` (components/ProductOverview.tsx).
 */
export function useAttention(productId?: string, includeOptional = false) {
  return useQuery({
    queryKey: ["attention", productId ?? "all", includeOptional],
    queryFn: () =>
      unwrap(
        api.GET("/api/attention", {
          params: { query: { product_id: productId, include_optional: includeOptional } },
        }),
      ),
    refetchInterval: 5_000,
  });
}
