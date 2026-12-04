/* _dedup_accel.c — Optional fast POPCNT Multi-Index Hashing scanner for kdam.dedup.
 * Compiled on-demand with gcc -O3 -shared -fPIC when indexing > 3500 images.
 */
#include <stdint.h>

int mih_scan_band(
    const uint64_t *d_flat,
    const uint64_t *p_flat,
    const int32_t *img_ids,
    const uint8_t *view_ids,
    const int32_t *order,
    const int32_t *lo,
    const int32_t *hi,
    int32_t n_queries,
    int32_t num_views,
    int32_t max_bucket,
    int max_df,
    int max_pf,
    int max_sf,
    int max_dc,
    int max_pc,
    int max_sc,
    int32_t *out_u,
    int32_t *out_v,
    int32_t *out_dist,
    uint8_t *out_flip,
    int32_t max_out
) {
    int32_t count = 0;
    for (int32_t q = 0; q < n_queries; q++) {
        int32_t start = lo[q];
        int32_t end = hi[q];
        int32_t bsize = end - start;
        if (bsize <= 0 || bsize > max_bucket) {
            continue;
        }
        int32_t qi = q >> 1;
        int32_t qv = q & 1;
        uint64_t qd = d_flat[(int64_t)qi * num_views + qv];
        uint64_t qp = p_flat[(int64_t)qi * num_views + qv];

        for (int32_t pos = start; pos < end; pos++) {
            int32_t target = order[pos];
            int32_t ti = img_ids[target];
            if (ti == qi) {
                continue;
            }
            uint8_t tv = view_ids[target];
            int dd = __builtin_popcountll(qd ^ d_flat[target]);
            int dp = __builtin_popcountll(qp ^ p_flat[target]);
            int dsum = dd + dp;
            int is_crop = (tv >= 2);
            int ok = is_crop
                ? (dd <= max_dc && dp <= max_pc && dsum <= max_sc)
                : (dd <= max_df && dp <= max_pf && dsum <= max_sf);
            if (ok) {
                if (count >= max_out) {
                    return count;
                }
                int32_t u = qi < ti ? qi : ti;
                int32_t v = qi < ti ? ti : qi;
                out_u[count] = u;
                out_v[count] = v;
                out_dist[count] = dsum;
                out_flip[count] = (uint8_t)((qv == 1) != (tv == 1));
                count++;
            }
        }
    }
    return count;
}
