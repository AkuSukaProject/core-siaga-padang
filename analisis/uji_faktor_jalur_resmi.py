r"""Uji sensitivitas faktor biaya jalur evakuasi resmi BPBD (JALUR_RESMI_FAKTOR di build_db.py).
Biaya ruas, syarat arah, dan graf cadangan jembatan meniru build_db.py seperti analisis/banding_porsi_kapasitas.py;
yang diubah hanya faktor jalur resmi. Tujuan ditahan tetap (TES rank 1 dari tb_routes dan TEA utama dari
tb_tea_routes), jadi yang terukur adalah pengaruh faktor terhadap JALAN yang dipilih menuju tujuan yang sama.
Keterjangkauan dihitung ulang dari semua TES/TEA lolos arah; rute zona hijau v2 memakai safe_eta di DB (tetap).
Semua angka t = 0 dari simpang, 0,894 m/s, ditimbang demand_jiwa.
Pemakaian: env\Scripts\python.exe analisis\uji_faktor_jalur_resmi.py <ranah_siaga_v4.db> <folder_keluaran>
Contoh: ... analisis\uji_faktor_jalur_resmi.py hasil_build\ranah_siaga_v4.db analisis\output\uji_faktor_jalur_resmi\2026.10.18"""
import os, sqlite3, sys
import numpy as np, pandas as pd
from scipy.sparse import csr_matrix
from scipy.sparse.csgraph import dijkstra
from pyproj import Transformer

sys.stdout.reconfigure(encoding="utf-8")
c = sqlite3.connect(sys.argv[1]); OUT = sys.argv[2]; os.makedirs(OUT, exist_ok=True)
q = lambda s: c.execute(s).fetchall()
m = dict(q("select kunci, nilai from tb_metadata"))
V = float(m["kecepatan_jalan_ms"]); VT = float(m["kecepatan_kolom_eta_ms"])
BATAS = float(m["batas_sempat_menit"]); BATAS20 = float(m["batas_waktu_menit"])
TOL = float(m["toleransi_mendekat_pantai_m"]); PEN = float(m["penalti_mendekat_pantai"])
BOBOT = float(m["bobot_per_meter_mendekat_pantai"]); PJEMB = float(m["penalti_jembatan"])
F_DB = float(m["jalur_resmi_faktor"])
SIN, DEKAT = float(m["arah_min_sin"]), float(m["arah_jarak_dekat_m"])
FAKTOR = [1.0, 0.9, 0.8, 0.7, 0.6, 0.5]
menit = lambda x: x / V / 60.0
ke_utm = Transformer.from_crs("EPSG:4326", "EPSG:32747", always_xy=True).transform

nd = pd.read_sql("select n.node_id, n.lat, n.lon, n.is_safe, i.d_pantai_m, i.demand_jiwa "
                 "from tb_nodes n join tb_node_info i using(node_id)", c)
N = len(nd); idx = {v: i for i, v in enumerate(nd.node_id)}
x, y = ke_utm(nd.lon.values, nd.lat.values)
dp = nd.d_pantai_m.to_numpy()
merah = np.flatnonzero(nd.is_safe.to_numpy() == 0)
dem = nd.demand_jiwa.to_numpy()[merah]
ar = np.arange(N)

e = pd.read_sql("select edge_id, u, v, length from tb_edges", c)
e["jemb"] = e.edge_id.isin({r[0] for r in q("select edge_id from tb_bridge_edges")})
e["a"], e["b"] = np.minimum(e.u, e.v), np.maximum(e.u, e.v)
e = e[e.a != e.b].sort_values("length").drop_duplicates(["a", "b"])
resmi = {(min(u, v), max(u, v)) for u, v in q("select u, v from tb_jalur_resmi")}
e["resmi"] = [(a, b) in resmi for a, b in zip(e.a, e.b)]
ia, ib = e.a.map(idx).to_numpy(), e.b.map(idx).to_numpy()
src, dst = np.concatenate([ia, ib]), np.concatenate([ib, ia])
L = np.concatenate([e.length.to_numpy()] * 2)
jemb = np.concatenate([e.jemb.to_numpy()] * 2); res = np.concatenate([e.resmi.to_numpy()] * 2)
wr = menit(L)
turun = dp[src] - dp[dst]

# Nilai ruas berarah src -> dst untuk dicari per (simpul, simpul berikutnya).
kunci = src.astype(np.int64) * N + dst
urut = np.argsort(kunci); kunci_s = kunci[urut]


def nilai_ruas(n, nh, vals):
    pos = np.searchsorted(kunci_s, n.astype(np.int64) * N + nh)
    return vals[urut][pos]


def graf(f):
    biaya = wr * np.where(turun > TOL, PEN, 1.0) * np.where(res, f, 1.0) + BOBOT * menit(np.maximum(turun, 0))
    W_t = csr_matrix((biaya[~jemb], (dst[~jemb], src[~jemb])), shape=(N, N))
    W_d = csr_matrix((biaya * np.where(jemb, PJEMB, 1.0), (dst, src)), shape=(N, N))
    return W_t, W_d


def pohon(W_t, W_d, sumber):
    """Untuk tiap fasilitas: waktu (menit), panjang (m), panjang di jalur resmi (m), jarak pantai terkecil
    sepanjang rute (m), dan apakah rute lewat graf cadangan jembatan; semua dari tiap simpul ke fasilitas."""
    bt, pt = dijkstra(W_t, indices=sumber, return_predecessors=True)
    bd, pd_ = dijkstra(W_d, indices=sumber, return_predecessors=True)
    pakai = np.isfinite(bt)
    pred = np.where(pakai, pt, pd_)
    ok = pred >= 0
    K = len(sumber)
    rows = np.repeat(ar[None, :], K, 0)
    nh = np.where(ok, pred, rows)
    w = np.zeros((K, N)); ln = np.zeros((K, N)); lr = np.zeros((K, N))
    w[ok] = nilai_ruas(rows[ok], nh[ok], wr)
    ln[ok] = nilai_ruas(rows[ok], nh[ok], L)
    lr[ok] = nilai_ruas(rows[ok], nh[ok], L * res)
    mn = np.broadcast_to(dp, (K, N)).copy()
    ptr = nh.copy()
    while True:
        ambil = lambda a: np.take_along_axis(a, ptr, 1)
        beda = ptr != rows
        w = w + np.where(beda, ambil(w), 0.0); ln = ln + np.where(beda, ambil(ln), 0.0)
        lr = lr + np.where(beda, ambil(lr), 0.0); mn = np.minimum(mn, ambil(mn))
        p2 = np.take_along_axis(ptr, ptr, 1)
        if np.array_equal(p2, ptr):
            break
        ptr = p2
    terjangkau = np.isfinite(np.where(pakai, bt, bd))
    return w, ln, lr, mn, terjangkau, ~pakai


def lolos_arah(fas):
    fx, fy = ke_utm(fas.lon.values, fas.lat.values)
    jarak = np.hypot(x[merah][None, :] - fx[:, None], y[merah][None, :] - fy[:, None])
    with np.errstate(divide="ignore", invalid="ignore"):
        return (jarak <= DEKAT) | ((fas.d_pantai_m.to_numpy()[:, None] - dp[merah][None, :]) / jarak > SIN)


tes = pd.read_sql("select t.tes_id, t.nama_tes, t.lat, t.lon, f.d_pantai_m, f.snap_dist_m, f.nearest_node_id "
                  "from tb_tes t join tb_fasilitas_info f on f.facility_id = t.tes_id order by t.rowid", c)
tea = pd.read_sql("select t.tea_id, t.lat, t.lon, f.d_pantai_m, f.snap_dist_m, t.nearest_node_id "
                  "from tb_tea t join tb_fasilitas_info f on f.facility_id = t.tea_id order by t.rowid", c)
s_tes = tes.nearest_node_id.map(idx).to_numpy(); s_tea = tea.nearest_node_id.map(idx).to_numpy()
arah_tes, arah_tea = lolos_arah(tes), lolos_arah(tea)

# Tujuan tetap: TES rank 1 dan TEA utama per simpul merah.
pos_merah = {nid: j for j, nid in enumerate(nd.node_id.to_numpy()[merah])}
k_tes = {n: k for k, n in enumerate(tes.nama_tes)}; k_tea = {t: k for k, t in enumerate(tea.tea_id)}
r1 = [(pos_merah[o], k_tes[t], e1) for o, t, e1 in q("select origin_node_id, rank_1_tes, rank_1_eta from tb_routes "
                                                       "where rank_1_tes is not null") if o in pos_merah]
r1j, r1k, r1eta = (np.array(a) for a in zip(*r1))
tr = [(pos_merah[o], k_tea[a], k_tea.get(b, -1)) for o, a, b in q("select origin_node_id, nearest_tea_id, alt_tea_id "
                                                                   "from tb_tea_routes") if o in pos_merah and a in k_tea]
trj, trk, trk2 = (np.array(a) for a in zip(*tr))
v2 = np.full(len(merah), np.inf)
for o, s in q("select origin_node_id, safe_eta from tb_safe_routes_v2"):
    if o in pos_merah and s is not None:
        v2[pos_merah[o]] = s * VT / V

hasil, dasar = {}, {}
for f in FAKTOR:
    W_t, W_d = graf(f)
    wT, lnT, lrT, mnT, okT, jbT = pohon(W_t, W_d, s_tes)
    wA, lnA, lrA, mnA, okA, _ = pohon(W_t, W_d, s_tea)
    etaT = (wT[:, merah] + menit(tes.snap_dist_m.to_numpy())[:, None])
    etaA = (wA[:, merah] + menit(tea.snap_dist_m.to_numpy())[:, None])
    etaT = np.where(okT[:, merah] & arah_tes, etaT, np.inf)
    etaA = np.where(okA[:, merah] & arah_tea, etaA, np.inf)
    mr = merah
    # Rute TES rank 1 (tujuan tetap)
    t_r1 = etaT[r1k, r1j]; ln_r1 = lnT[r1k, mr[r1j]]; lr_r1 = lrT[r1k, mr[r1j]]
    dekat_r1 = dp[mr[r1j]] - mnT[r1k, mr[r1j]]
    # Rute TEA utama (tujuan tetap)
    t_a = etaA[trk, trj]; ln_a = lnA[trk, mr[trj]]; lr_a = lrA[trk, mr[trj]]
    dekat_a = dp[mr[trj]] - mnA[trk, mr[trj]]
    # Keterjangkauan: tujuan apa pun (TES lolos arah, TEA utama/alternatif, zona hijau v2 tetap)
    keluar = v2.copy()
    keluar[trj] = np.minimum(keluar[trj], t_a)
    ada2 = trk2 >= 0
    keluar[trj[ada2]] = np.minimum(keluar[trj[ada2]], etaA[trk2[ada2], trj[ada2]])
    terbaik = np.minimum(keluar, etaT.min(0))
    d1, da = dem[r1j], dem[trj]
    if f == FAKTOR[0]:
        dasar = {"t_r1": t_r1, "t_a": t_a, "ln_r1": ln_r1}
    if f == F_DB:
        cek = np.abs(t_r1 * V / VT - r1eta)
        print(f"Validasi f = {F_DB}: |ETA hitung ulang - rank_1_eta DB| median {np.median(cek):.4f}, "
              f"maks {cek.max():.4f} menit tabel ({len(cek):,} rute)")
    tambah = t_r1 - dasar["t_r1"]; tambah_a = t_a - dasar["t_a"]
    if f == F_DB:
        terbesar = np.argsort(-tambah)[:5]
        print(f"Tambahan waktu terbesar pada f = {F_DB} (TES rank 1):")
        for i in terbesar:
            print(f"  simpul {nd.node_id.iloc[mr[r1j[i]]]} -> {tes.nama_tes.iloc[r1k[i]]}: "
                  f"{dasar['t_r1'][i]:.1f} -> {t_r1[i]:.1f} menit, {d1[i]:.1f} jiwa, "
                  f"lewat graf jembatan: {bool(jbT[r1k[i], mr[r1j[i]]])}, "
                  f"jalur resmi {lr_r1[i]:.0f} dari {ln_r1[i]:.0f} m, mendekat pantai {dekat_r1[i]:.0f} m")
    hasil[f] = {
        "TES r1: % panjang di jalur resmi": lr_r1 @ d1 / (ln_r1 @ d1) * 100,
        "TES r1: % jiwa yang rutenya memakai jalur resmi": d1[lr_r1 > 0].sum() / d1.sum() * 100,
        "TES r1: % jiwa rutenya berubah dari f=1,0": d1[np.abs(ln_r1 - dasar["ln_r1"]) > 1].sum() / d1.sum() * 100,
        "TES r1: tambahan waktu rata-rata (detik)": tambah @ d1 / d1.sum() * 60,
        "TES r1: tambahan waktu p95 (detik)": np.percentile(tambah, 95) * 60,
        "TES r1: tambahan waktu maks (detik)": tambah.max() * 60,
        "TES r1: % jiwa tambahan > 1 menit": d1[tambah > 1].sum() / d1.sum() * 100,
        "TES r1: % jiwa tiba <= 15 menit": d1[t_r1 <= BATAS].sum() / d1.sum() * 100,
        "TES r1: % jiwa rute mendekat pantai > 50 m": d1[dekat_r1 > 50].sum() / d1.sum() * 100,
        "TEA utama: % panjang di jalur resmi": lr_a @ da / (ln_a @ da) * 100,
        "TEA utama: tambahan waktu rata-rata (detik)": tambah_a @ da / da.sum() * 60,
        "TEA utama: % jiwa rute mendekat pantai > 50 m": da[dekat_a > 50].sum() / da.sum() * 100,
        "Semua tujuan: % jiwa terjangkau <= 15 menit": dem[terbaik <= BATAS].sum() / dem.sum() * 100,
        "Semua tujuan: % jiwa terjangkau <= 20 menit": dem[terbaik <= BATAS20].sum() / dem.sum() * 100,
    }
    print(f"f = {f}: selesai")

tabel = pd.DataFrame(hasil)
tabel.columns = [f"{f:.1f}".replace(".", ",") + (" (dipakai)" if f == F_DB else "") for f in FAKTOR]
pd.set_option("display.width", 200)
print(f"\nPenyebut TES r1: {len(r1j):,} simpang, {dem[r1j].sum():,.0f} jiwa | TEA utama: {len(trj):,} simpang | "
      f"semua: {len(merah):,} simpang, {dem.sum():,.0f} jiwa")
print(tabel.round(2).to_string())
tabel.round(3).to_csv(os.path.join(OUT, "ringkasan.csv"), encoding="utf-8")
