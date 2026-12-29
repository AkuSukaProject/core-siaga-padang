"""
BUILDER DATABASE SIAGA PADANG V4 (DATA BPBD 2023-2027 & ATURAN EVAKUASI BPBD)

Menggantikan rantai lama core.py -> build_db_v2_with_tea.py -> spatial/1..4 (diarsipkan di legacy/pipeline_db/).
Seluruh aturan mengacu ke docs/aturan_evakuasi_bpbd.md.

Isi DB mengikuti kontrak DB aplikasi (repo siagapadang, docs/PEMBAGIAN_TUGAS_BPBD.md §1 dan §2.1).

Sumber data (folder "Data BPBD/", rincian & daftar data yang sengaja tidak dipakai: docs/build_db_v4.md):
  - SHP kecamatan/2_TES_TEA_Padang.shp      : titik TES & TEA (digitasi staf GIS BPBD, Kelurahan Tangguh / latihan 2025)
  - Daftar Shelter OK.xlsx                   : daftar resmi BPBD 2019 ("TES OK", penentu sumber BPBD) & verifikasi 2019
  - SHP kecamatan/Jalur_evakuasi_Padang.shp : jalur evakuasi resmi per RT/RW (diutamakan saat routing)
  - KRB .../03_TEMATIK/Bahaya.gdb            : raster Peta_Bahaya_Tsunami (zona merah)
  - KRB .../02_BASEMAP/Basemap.gdb           : batas kelurahan, sungai (cadangan jembatan), jejak bangunan
  - KRB .../04_TABEL/FINAL MATRIKS ...xlsx   : profil tsunami per kelurahan (penduduk terpapar, kelompok rentan, risiko)
Graf jalan: padang_full.graphml (OSM). Garis pantai & jembatan: data_osm/ (OSM, ODbL).

Pemakaian: python build_db.py [--versi 2026.10.12]

Keluaran (folder hasil_build/): ranah_siaga_v4.db, ranah_siaga_v4.db.zip, dataset_manifest.json,
dataset_manifest_android.json (format aset aplikasi), daftar_tes_tea.csv (H-1), bpbd_2019_tanpa_titik.csv,
peta_celah_kelurahan.csv (H-7).
"""
import sys
import os
import re
import time
import sqlite3
import hashlib
import json
import math
import argparse
import zipfile
import difflib
from collections import Counter
from datetime import datetime

import numpy as np
import pandas as pd
import geopandas as gpd
import networkx as nx
import rasterio
import rasterio.features
import shapely
from shapely import wkt as shapely_wkt
from shapely.geometry import shape, LineString
from scipy.sparse import csr_matrix
from scipy.sparse.csgraph import dijkstra
from scipy import ndimage
from scipy.spatial import cKDTree
import contourpy
from pyproj import Transformer

sys.stdout.reconfigure(encoding='utf-8')
# Semua path relatif terhadap root repositori, dari folder mana pun skrip dijalankan.
os.chdir(os.path.dirname(os.path.abspath(__file__)))

_arg = argparse.ArgumentParser(description="Bangun hasil_build/ranah_siaga_v4.db dari data BPBD")
_arg.add_argument("--versi", help="Label versi dataset (angka bertingkat, mis. 2026.10.12). Bawaan: tanggal build.")
_arg.add_argument("--graf", default="padang_full.graphml",
                  help="Graf jalan OSMnx (.graphml). Mis. graf data 2026.10.16: git show 23854a4:padang_full.graphml")
ARGS = _arg.parse_args()

# ==============================================================================
# KONFIGURASI (rujukan: docs/aturan_evakuasi_bpbd.md)
# ==============================================================================
# Kecepatan berjalan orang paling lemah: 2 mph = 3,22 km/jam (FEMA P-646), dipakai BPBD
# untuk radius layanan 1 km / 20 menit (bagian 4). Dipakai untuk semua keputusan di engine.
KECEPATAN_JALAN_MS = 0.894
# Satuan kolom waktu tempuh yang dibaca aplikasi (rank_k_eta, safe_eta): kontrak DB
# (siagapadang docs/PEMBAGIAN_TUGAS_BPBD.md §2.1) menetapkan 1,2 m/s; aplikasi yang mengubahnya
# ke laju rujukan, supaya tidak terhitung dua kali. ETA tersimpan = ETA riil x 0,894 / 1,2.
KECEPATAN_TABEL_MS = 1.2
# Batas waktu evakuasi skenario terburuk BPBD (bagian 3).
BATAS_WAKTU_MENIT = 20.0
# Batas "sempat" untuk memilih tujuan, sama dengan aplikasi (keputusan tim 12 Oktober, K-B6): 20 menit dikurangi
# cadangan 5 menit untuk waktu gempa yang meleset, orang yang lebih lambat, dan jalan tertutup.
# Setara eta tabel <= 15 x 0,894 / 1,2 = 11,175 menit.
CADANGAN_WAKTU_MENIT = 5.0
BATAS_SEMPAT_MENIT = BATAS_WAKTU_MENIT - CADANGAN_WAKTU_MENIT
# Aturan menjauhi pantai (bagian 5.1.1), dua lapis penalti di jalur:
#  - setiap meter rute bergerak ke arah pantai dihitung seperti berjalan BOBOT meter tambahan
#    (mencegah rute "merayap" ke pantai lewat banyak ruas pendek; jalan sejajar pantai nyaris tak kena);
#  - ruas yang sekaligus mendekati pantai lebih dari toleransi dikalikan PENALTI.
# Nilai dipilih dari uji sensitivitas (docs/build_db_v4.md): larangan total membuat sebagian warga
# Koto Tangah tidak punya jalan keluar, jadi penalti dipakai alih-alih larangan.
TOLERANSI_MENDEKAT_PANTAI_M = 50.0
PENALTI_MENDEKAT_PANTAI = 50.0
BOBOT_PER_METER_MENDEKAT_PANTAI = 10.0
# Syarat arah tujuan (asumsi kerja K-B1, PEMBAGIAN_TUGAS_BPBD.md §1), berlaku untuk TES, TEA, dan
# zona aman: tujuan harus MENJAUH, yaitu (jarak_pantai tujuan - jarak_pantai asal) / jarak lurus
# > sin 15 derajat. Sejajar (dalam +-15 derajat) tidak boleh. Tujuan <= 100 m tidak dinilai arahnya.
# Skrip audit tim (docs/audit/analisis_masukan_bpbd.py) memakai ambang 0,26; engine menambah margin 0,01
# agar pembulatan jarak_pantai_m, proyeksi, dan garis pantai yang sedikit berbeda tidak membalik kelas arah.
ARAH_MIN_SIN = 0.26 + 0.01
ARAH_JARAK_DEKAT_M = 100.0
# Kantong aman: bagian zona aman yang dikelilingi zona merah dan luasnya < nilai ini tidak dijadikan
# tujuan evakuasi (warga harus keluar dari zona merah, bukan berhenti di pulau kecil di tengahnya).
LUAS_MIN_ZONA_AMAN_HA = 50.0
# Jembatan (asumsi kerja K-B2): yang dihindari jembatan > 10 m. Rute dicari dulu pada graf tanpa
# jembatan itu; hanya bila tujuan tidak terjangkau tanpa jembatan, rute lewat jembatan dipakai sebagai
# cadangan (dengan penalti agar jembatan sesedikit mungkin) dan ditandai di tb_node_info.
JEMBATAN_MIN_M = 10.0
PENALTI_JEMBATAN = 20.0
# Bila data jembatan OSM (data_osm/jembatan_osm.json) belum ada, panjang badan jembatan diperkirakan
# dari lebar sungai BPBD yang dipotong ruas (+ kepala jembatan); lebar > nilai ini dianggap > 10 m.
JEMBATAN_LEBAR_SUNGAI_MIN_M = 5.0
# Lantai yang dianggap terendam landaan 8-10 m (bagian 6.1). Hanya dipakai untuk estimasi kapasitas
# (lantai di atasnya yang dihitung). Kelayakan TES mengikuti penilaian BPBD ("tidak potensial"), bukan
# angka lantai: di data BPBD 2019 bangunan 2 lantai hampir selalu "tidak potensial", kecuali Masjid Raya
# Sumbar yang dinilai potensial; tim aplikasi juga tidak menetapkan minimal lantai sendiri.
LANTAI_TERENDAM = 2
# Titik TES/TEA bernama & berjenis sama yang berjarak <= nilai ini dianggap tempat yang sama dan
# digabung (syarat nama unik H-1); yang lebih jauh dianggap tempat berbeda dan namanya dibedakan.
GABUNG_JARAK_M = 100.0
# Zona merah dari raster KRB 30 m: lubang kering dan kepingan zona hijau yang lebih kecil dari ini, yang
# dikelilingi zona merah, ikut dijadikan zona merah (di bawah ketelitian raster; arah aman).
LUAS_MIN_KEPINGAN_HA = 1.0
# Ambang kemiripan nama untuk mencocokkan TES 2025 dengan daftar verifikasi 2019.
AMBANG_KEMIRIPAN_NAMA = 0.88
# Jalur evakuasi resmi BPBD/Kelurahan Tangguh diutamakan ("ikuti rambu evakuasi", bagian 11):
# ruas yang >= 80% panjangnya berada <= 15 m dari jalur resmi mendapat faktor biaya 0,8.
JALUR_RESMI_JARAK_M = 15.0
JALUR_RESMI_FAKTOR = 0.8
# Estimasi kapasitas TES dari jejak bangunan (bila BPBD 2025 & 2019 kosong): hanya lantai di atas
# lantai 2 yang dihitung aman dari landaan 8-10 m (bagian 6.1), standar BPBD 1 m2/orang (bagian 6.3).
M2_PER_ORANG = 1.0
LANTAI_ASUMSI = 3
JARAK_MAKS_JEJAK_BANGUNAN_M = 25.0

CRS_METER = "EPSG:32747"  # UTM 47S
DIR_BPBD = "Data BPBD"
DIR_KRB = os.path.join(DIR_BPBD, "KRB Padang [2023-2027]")
FILE_TES_TEA = os.path.join(DIR_BPBD, "SHP kecamatan", "2_TES_TEA_Padang.shp")
FILE_JALUR = os.path.join(DIR_BPBD, "SHP kecamatan", "Jalur_evakuasi_Padang.shp")
FILE_BASEMAP = os.path.join(DIR_KRB, "02_BASEMAP", "Basemap.gdb")
RASTER_TSUNAMI = "OpenFileGDB:" + os.path.join(DIR_KRB, "03_TEMATIK", "Bahaya.gdb") + ":Peta_Bahaya_Tsunami"
FILE_KRB_TABEL = os.path.join(DIR_KRB, "04_TABEL", "FINAL MATRIKS KRB KOTA PADANG - DOKUMEN.xlsx")
FILE_SHELTER_2019 = os.path.join(DIR_BPBD, "Daftar Shelter OK.xlsx")
FILE_GRAF = ARGS.graf
# Data OpenStreetMap pendukung (c) kontributor OSM, ODbL: garis pantai (natural=coastline) untuk
# jarak_pantai_m (kontrak H-3) dan, bila ada, ruas jembatan dengan panjang badannya (H-4).
FILE_PANTAI_OSM = os.path.join("data_osm", "pantai_osm.json")
FILE_JEMBATAN_OSM = os.path.join("data_osm", "jembatan_osm.json")
# Koordinat bangunan daftar resmi BPBD 2019 yang tidak punya titik di data 2025, dicari lewat OSM Nominatim
# dan diperiksa nama + jalannya (hasil: sudah_ada_di_data_2025 / baru_cocok / ragu / tidak_ditemukan).
FILE_GEOKODE_BPBD = os.path.join("data_osm", "geokode_daftar_resmi_bpbd.csv")
# Zona rawan tsunami dari peta evakuasi BPBD (Peta TES dan Potensial Shelter, 1:15.000, Blue Line), hasil
# digitasi data_bpbd_digitasi/digitasi_peta_evakuasi.py. Zona merah = landaan KRB + zona ini.
FILE_ZONA_PETA_EVAKUASI = os.path.join("data_bpbd_digitasi", "zona_rawan_peta_evakuasi_bpbd.geojson")
# Ketelitian digitasi peta evakuasi (± 20-40 m): TEA baru dianggap di dalam zona hasil digitasi bila lebih dari
# jarak ini ke dalam, supaya TEA di tepi zona (mis. Bukit Datar, 4 m) tidak gugur karena selisih digitasi.
TOLERANSI_DIGITASI_M = 30.0
# Jarak maksimum titik geokode ke titik TES 2025 yang dianggap bangunan yang sama.
JARAK_MAKS_GEOKODE_M = 100.0
DIR_HASIL = "hasil_build"
DB_PATH = os.path.join(DIR_HASIL, "ranah_siaga_v4.db")
# Paket distribusi untuk aplikasi (zip deterministik) dan manifestnya.
ZIP_PATH = DB_PATH + ".zip"
MANIFEST_PATH = os.path.join(DIR_HASIL, "dataset_manifest.json")
# Format yang dibaca aplikasi dari assets/dataset_manifest.json (DatasetStorage.kt):
# checksum & size_bytes milik file .db tanpa zip.
MANIFEST_ANDROID_PATH = os.path.join(DIR_HASIL, "dataset_manifest_android.json")

INF = np.inf
start_total = time.time()


def langkah(teks):
    print(f"\n[{time.time() - start_total:6.1f}s] {teks}")


def bersihkan_angka_osm(val, default=50.0):
    if val is None or (isinstance(val, float) and np.isnan(val)):
        return default
    val = str(val).strip()
    match = re.search(r"(\d+(\.\d+)?)", val)
    return float(match.group(1)) if match else default


def norm_nama(s):
    s = str(s).upper()
    s = re.sub(r"[^A-Z0-9 ]", " ", s)
    s = re.sub(r"\bSDN\b", "SD", s)
    s = re.sub(r"\bSMPN\b", "SMP", s)
    s = re.sub(r"\bSMAN\b", "SMA", s)
    s = re.sub(r"\bPADANG\b", "", s)
    return re.sub(r"\s+", " ", s).strip()


def norm_kel(s):
    return re.sub(r"\s+", " ", str(s).upper().replace("-", " ")).strip()


_ROMAWI = re.compile(r"^(?=[IVX]+$)X{0,3}(?:IX|IV|V?I{0,3})$", re.I)


def judul(teks):
    """Huruf awal kapital seperti str.title(), tetapi angka Romawi tetap kapital ("Nan XX", bukan "Nan Xx")."""
    if teks is None or (isinstance(teks, float) and np.isnan(teks)):
        return ""
    return " ".join(w.upper() if _ROMAWI.match(w) else w.capitalize() for w in str(teks).split())


def menit(meter):
    return meter / KECEPATAN_JALAN_MS / 60.0


def bulatkan_wkt(geom, desimal=6):
    return shapely.set_precision(geom, 10 ** -desimal).wkt if geom is not None else None


def wkt_multipolygon(geom, desimal=7):
    """WKT MULTIPOLYGON 2D dengan 7 desimal (kontrak §2.1), juga untuk poligon tunggal."""
    geom = shapely.set_precision(geom, 10 ** -desimal)
    bagian = [g for g in shapely.get_parts(geom) if g.geom_type == "Polygon" and not g.is_empty]
    return shapely.MultiPolygon(bagian).wkt


for f in [FILE_TES_TEA, FILE_JALUR, FILE_BASEMAP, FILE_KRB_TABEL, FILE_SHELTER_2019, FILE_GRAF]:
    if not os.path.exists(f):
        sys.exit(f"[ERROR] Berkas sumber tidak ditemukan: {f}\n"
                 f"        (shapefile TES/TEA diekstrak dari 'Data BPBD/SHP kecamatan.rar')")

print("=" * 80)
print("BUILDER DATABASE SIAGA PADANG V4 - DATA BPBD & ATURAN EVAKUASI BPBD")
print("=" * 80)

# ==============================================================================
# 1. DATA DASAR BPBD: KELURAHAN, LAUT, SUNGAI, RASTER BAHAYA TSUNAMI
# ==============================================================================
langkah("[1/9] Memuat basemap BPBD (kelurahan, batimetri, sungai, bangunan), jalur evakuasi, raster bahaya...")
gdf_kel = gpd.read_file(FILE_BASEMAP, layer="Batas_Administrasi_Kelurahan_AR").to_crs(CRS_METER)
gdf_kel["KEL"] = gdf_kel["Kelurahan"].map(norm_kel)
gdf_kel["KEC"] = gdf_kel["Kecamatan"].map(norm_kel)
gdf_kel = gdf_kel[["KEL", "KEC", "geometry"]]

# Garis pantai: OSM natural=coastline (kontrak H-3, sama dengan skrip audit tim aplikasi). Batimetri BPBD
# hanya cadangan bila berkas OSM tidak ada; selisih keduanya di zona merah: median 1 m, maks 70 m.
if os.path.exists(FILE_PANTAI_OSM):
    _ke_m = Transformer.from_crs("EPSG:4326", CRS_METER, always_xy=True)
    laut = shapely.union_all([LineString(list(zip(*_ke_m.transform([p["lon"] for p in w["geometry"]], [p["lat"] for p in w["geometry"]]))))
                              for w in json.load(open(FILE_PANTAI_OSM, encoding="utf-8"))["elements"]])
    SUMBER_PANTAI = "OpenStreetMap natural=coastline (data_osm/pantai_osm.json)"
else:
    laut = gpd.read_file(FILE_BASEMAP, layer="Bathimetri_Padang").to_crs(CRS_METER).union_all()
    SUMBER_PANTAI = "BPBD Basemap.gdb Bathimetri_Padang"
sungai = gpd.read_file(FILE_BASEMAP, layer="Sungai_AR").to_crs(CRS_METER).union_all()
shapely.prepare(laut)
shapely.prepare(sungai)

# Jejak bangunan RTRW (dipakai untuk sebaran penduduk & estimasi kapasitas TES).
bangunan = gpd.read_file(FILE_BASEMAP, layer="Bangunan_AR", columns=[]).to_crs(CRS_METER)
bangunan = bangunan[bangunan.geometry.notna() & ~bangunan.geometry.is_empty].reset_index(drop=True)
luas_bangunan = bangunan.area.to_numpy()
pusat_bangunan = bangunan.geometry.centroid
pohon_bangunan = shapely.STRtree(bangunan.geometry.values)

# Jalur evakuasi resmi (digitasi BPBD per RT/RW).
gdf_jalur = gpd.read_file(FILE_JALUR).to_crs(CRS_METER)
gdf_jalur = gdf_jalur[gdf_jalur.geometry.notna() & ~gdf_jalur.geometry.is_empty]
pohon_jalur = shapely.STRtree(gdf_jalur.geometry.values)


class Raster:
    """Pembaca nilai raster BPBD di titik (meter UTM). NaN = di luar data."""

    def __init__(self, path):
        self.src = rasterio.open(path)
        self.data = self.src.read(1, masked=True)
        self.crs = self.src.crs.to_wkt()
        self.ke_raster = Transformer.from_crs(CRS_METER, self.crs, always_xy=True)

    def sel(self, x_m, y_m):
        """(baris, kolom, di_dalam) sel raster untuk titik meter UTM."""
        rx, ry = self.ke_raster.transform(np.asarray(x_m, dtype=float), np.asarray(y_m, dtype=float))
        rows, cols = rasterio.transform.rowcol(self.src.transform, rx, ry)
        rows, cols = np.atleast_1d(rows), np.atleast_1d(cols)
        di_dalam = (rows >= 0) & (rows < self.src.height) & (cols >= 0) & (cols < self.src.width)
        return rows, cols, di_dalam

    def sampel(self, x_m, y_m):
        rows, cols, di_dalam = self.sel(x_m, y_m)
        hasil = np.full(rows.shape, np.nan)
        nilai = self.data[rows[di_dalam], cols[di_dalam]]
        hasil[di_dalam] = np.where(np.ma.getmaskarray(nilai), np.nan, np.ma.getdata(nilai))
        return hasil


r_tsunami = Raster(RASTER_TSUNAMI)
raster_src, raster_bahaya, raster_crs = r_tsunami.src, r_tsunami.data, r_tsunami.crs
sampel_bahaya = r_tsunami.sampel

print(f"      Kelurahan: {len(gdf_kel)} | Sel landaan tsunami: {raster_bahaya.count():,} "
      f"({raster_bahaya.count() * 0.09:,.0f} ha) | Bangunan: {len(bangunan):,} | Ruas jalur evakuasi resmi: {len(gdf_jalur):,}")


def kontur_landaan():
    """Poligon landaan dari raster KRB dengan kontur sub-piksel (marching squares, level 0,5 di antara pusat sel).
    Tepinya mengikuti raster tanpa tangga 30 m; luasnya setara jumlah sel."""
    t = raster_src.transform
    z = np.pad((~np.ma.getmaskarray(raster_bahaya)).astype(float), 1)
    gx = t.c + (np.arange(z.shape[1]) - 0.5) * t.a
    gy = t.f + (np.arange(z.shape[0]) - 0.5) * t.e
    titik_l, offset_l = contourpy.contour_generator(gx, gy, z, fill_type=contourpy.FillType.OuterOffset).filled(0.5, 2.0)
    ke_m = Transformer.from_crs(raster_crs, CRS_METER, always_xy=True)
    hasil = []
    for titik, offset in zip(titik_l, offset_l):
        xx, yy = ke_m.transform(titik[:, 0], titik[:, 1])
        cincin = [np.column_stack([xx[a:b], yy[a:b]]) for a, b in zip(offset[:-1], offset[1:])]
        hasil.append(shapely.Polygon(cincin[0], cincin[1:]))
    return shapely.make_valid(shapely.union_all(hasil))


def daratan_dari_pantai(kota):
    """Daratan di sekitar kota: muka hasil memotong kotak sekitar kota dengan garis pantai OSM, yang memuat
    sebagian besar kota (daratan utama) atau sebagian besar isinya kota (pulau). Batas kelurahan BPBD menjorok
    ke laut di beberapa tempat (± 235 ha), raster KRB juga (± 330 ha), jadi zona dipotong ke daratan ini."""
    if not SUMBER_PANTAI.startswith("OpenStreetMap"):
        return kota
    kotak = shapely.box(*kota.buffer(3000).bounds)
    muka = shapely.get_parts(shapely.polygonize(shapely.get_parts(shapely.union_all([laut.intersection(kotak), kotak.boundary]))))
    isi_kota = np.array([f.intersection(kota).area for f in muka])
    return shapely.union_all([f for f, a in zip(muka, isi_kota) if a > 0.5 * f.area or a > 0.1 * kota.area])


# Zona merah (dipakai bersama oleh poligon tb_inundation_zones, is_safe simpul, TEA di landaan, dan sebaran
# penduduk) supaya peta dan rute selalu sepakat. Dipotong ke daratan (garis pantai OSM, kontrak H-3), bukan ke
# batas kelurahan: pita pantai di darat yang di luar poligon kelurahan BPBD tetap zona merah.
kota = gdf_kel.union_all()
daratan = daratan_dari_pantai(kota)
kota_darat = kota.intersection(daratan)
zona_krb = kontur_landaan()
if os.path.exists(FILE_ZONA_PETA_EVAKUASI):
    _pe = gpd.read_file(FILE_ZONA_PETA_EVAKUASI).to_crs(CRS_METER).set_index("nama").geometry
    zona_peta_evakuasi, cakupan_peta_evakuasi = _pe["zona_rawan_peta_evakuasi"], _pe["cakupan_peta"]
    SUMBER_ZONA = ("Raster Peta_Bahaya_Tsunami KRB 2023-2027 (BPBD) digabung dengan zona rawan tsunami peta evakuasi "
                   "BPBD (Peta TES dan Potensial Shelter 1:15.000, digitasi data_bpbd_digitasi/), dipotong garis pantai OSM")
else:
    zona_peta_evakuasi = cakupan_peta_evakuasi = shapely.Polygon()
    SUMBER_ZONA = "Raster Peta_Bahaya_Tsunami KRB 2023-2027 (BPBD), dipotong garis pantai OSM"
zona_merah = shapely.union_all([zona_krb, zona_peta_evakuasi]).intersection(daratan).simplify(1.0)
batas_kepingan = LUAS_MIN_KEPINGAN_HA * 1e4
zona_merah = shapely.union_all([shapely.Polygon(p.exterior, [h for h in p.interiors if shapely.Polygon(h).area >= batas_kepingan])
                                for p in shapely.get_parts(zona_merah)])
# Kepingan hijau kecil yang hanya berbatasan dengan zona merah atau sisi luar kota (laut), misalnya serpihan pantai
# di antara kontur dan batas kelurahan.
# Pulau kecil yang tidak bersentuhan dengan zona merah tetap mengikuti raster (bukan zona merah).
_dekat_merah = zona_merah.buffer(1.0)
_tepi_merah = _dekat_merah.union(kota_darat.boundary.buffer(1.0))
_keping_hijau = [p for p in shapely.get_parts(kota_darat.difference(zona_merah))
                 if p.area < batas_kepingan and p.boundary.difference(_tepi_merah).length < 1.0
                 and p.boundary.intersection(_dekat_merah).length > 1.0]
zona_merah = shapely.make_valid(shapely.union_all([zona_merah] + _keping_hijau))
shapely.prepare(zona_merah)
print(f"      Zona peta evakuasi BPBD: {zona_peta_evakuasi.area / 1e4:,.0f} ha (cakupan peta {cakupan_peta_evakuasi.area / 1e4:,.0f} ha) | "
      f"tambahan terhadap landaan KRB: {zona_peta_evakuasi.difference(zona_krb).intersection(daratan).area / 1e4:,.0f} ha")
print(f"      Zona merah (KRB + peta evakuasi, dipotong ke daratan OSM): {zona_merah.area / 1e4:,.0f} ha, "
      f"{zona_merah.difference(kota).area / 1e4:,.0f} ha di pita pantai luar batas kelurahan | {len(_keping_hijau)} kepingan hijau "
      f"< {LUAS_MIN_KEPINGAN_HA:g} ha digabung | batas kelurahan di laut: {kota.difference(daratan).area / 1e4:,.0f} ha (dibuang)")


def di_zona_merah(x_m, y_m):
    titik = shapely.points(np.asarray(x_m, dtype=float), np.asarray(y_m, dtype=float))
    return shapely.intersects(zona_merah, titik)

# ==============================================================================
# 2. GRAF JALAN: ATRIBUT NODE (ZONA MERAH, JARAK KE PANTAI, KELURAHAN)
# ==============================================================================
langkah("[2/9] Membaca graf jalan dan menghitung atribut node...")
G = nx.read_graphml(FILE_GRAF).to_undirected()
node_ids = np.array([int(n) for n in G.nodes])
lon = np.array([float(d["x"]) for _, d in G.nodes(data=True)])
lat = np.array([float(d["y"]) for _, d in G.nodes(data=True)])
N = len(node_ids)
idx_of = {str(n): i for i, n in enumerate(node_ids)}

ke_meter = Transformer.from_crs("EPSG:4326", CRS_METER, always_xy=True)
x_node, y_node = ke_meter.transform(lon, lat)
titik_node = shapely.points(x_node, y_node)

indeks_bahaya_node = sampel_bahaya(x_node, y_node)
is_safe = np.where(di_zona_merah(x_node, y_node), 0, 1)
d_pantai = shapely.distance(titik_node, laut)

gdf_nodes = gpd.GeoDataFrame({"i": np.arange(N)}, geometry=titik_node, crs=CRS_METER)
join = gpd.sjoin(gdf_nodes, gdf_kel, how="left", predicate="within").drop_duplicates("i").sort_values("i")
kel_node = join["KEL"].fillna("").to_numpy()
print(f"      Node: {N:,} | di zona merah: {(is_safe == 0).sum():,} | di luar batas kota: {(kel_node == '').sum():,}")

# ==============================================================================
# 3. RUAS JALAN: BOBOT BERARAH (PENALTI PANTAI, JEMBATAN > 10 M, JALUR RESMI)
# ==============================================================================
langkah("[3/9] Menyusun bobot ruas berarah (aturan pantai, jembatan, jalur resmi)...")
pasangan = {}
edge_rows, edge_jembatan_tag = [], []
for u, v, k, data in G.edges(keys=True, data=True):
    panjang = bersihkan_angka_osm(data.get("length", 50.0))
    geom_str = str(data.get("geometry", ""))
    edge_rows.append((int(u), int(v), float(panjang), geom_str))
    edge_jembatan_tag.append("yes" in str(data.get("bridge", "")) or "viaduct" in str(data.get("bridge", "")))
    iu, iv = idx_of[u], idx_of[v]
    if iu == iv:
        continue
    kunci = (min(iu, iv), max(iu, iv))
    lama = pasangan.get(kunci)
    if lama is None or panjang < lama[0]:
        pasangan[kunci] = (panjang, len(edge_rows) - 1, geom_str)

kunci_arr = np.array(list(pasangan.keys()))
nilai_pasangan = list(pasangan.values())
panjang_arr = np.array([p[0] for p in nilai_pasangan])


def garis_derajat_ruas(geom_str, a, b):
    """Geometri ruas (derajat, lon lat); ruas lurus tanpa geometri memakai kedua simpulnya."""
    if geom_str.startswith("LINESTRING"):
        return shapely_wkt.loads(geom_str)
    return LineString([(lon[a], lat[a]), (lon[b], lat[b])])


def ke_meter_arr(garis):
    return shapely.transform(garis, lambda c: np.column_stack(ke_meter.transform(c[:, 0], c[:, 1])))


# Geometri ruas dalam meter (satu kali proyeksi untuk semua koordinat).
garis_ruas = ke_meter_arr(np.array([garis_derajat_ruas(p[2], a, b) for p, (a, b) in zip(nilai_pasangan, kunci_arr)],
                                   dtype=object))

# Jembatan > 10 m per baris tb_edges (kontrak H-4, tb_bridge_edges).
#  - Dengan data OSM: ruas memuat segmen way bridge=* yang panjang badannya > 10 m (cara skrip audit tim).
#  - Tanpa data OSM: badan jembatan diperkirakan dari lebar sungai BPBD yang dipotong ruas.
baris_tag = np.flatnonzero(edge_jembatan_tag)
garis_tag = [garis_derajat_ruas(edge_rows[j][3], idx_of[str(edge_rows[j][0])], idx_of[str(edge_rows[j][1])]) for j in baris_tag]
jembatan_besar_baris = np.zeros(len(edge_rows), dtype=bool)
if os.path.exists(FILE_JEMBATAN_OSM):
    def rd6(x):
        return round(float(x), 6)
    pasangan_jembatan = set()
    for w in json.load(open(FILE_JEMBATAN_OSM, encoding="utf-8"))["elements"]:
        xs, ys = ke_meter.transform([p["lon"] for p in w["geometry"]], [p["lat"] for p in w["geometry"]])
        if LineString(list(zip(xs, ys))).length <= JEMBATAN_MIN_M:
            continue
        titik = [(rd6(p["lon"]), rd6(p["lat"])) for p in w["geometry"]]
        pasangan_jembatan.update(frozenset(t) for t in zip(titik, titik[1:]))
    for j, g in zip(baris_tag, garis_tag):
        koord = [(rd6(x), rd6(y)) for x, y in g.coords]
        jembatan_besar_baris[j] = any(frozenset(t) in pasangan_jembatan for t in zip(koord, koord[1:]))
    SUMBER_JEMBATAN = f"OpenStreetMap highway+bridge, badan jembatan > {JEMBATAN_MIN_M:g} m (data_osm/jembatan_osm.json)"
else:
    sungai = gpd.read_file(FILE_BASEMAP, layer="Sungai_AR").to_crs(CRS_METER).union_all()
    shapely.prepare(sungai)
    lebar = shapely.length(shapely.intersection(ke_meter_arr(np.array(garis_tag, dtype=object)), sungai))
    jembatan_besar_baris[baris_tag] = lebar > JEMBATAN_LEBAR_SUNGAI_MIN_M
    SUMBER_JEMBATAN = (f"Perkiraan: ruas OSM bertag bridge yang memotong sungai BPBD (Sungai_AR) selebar "
                       f"> {JEMBATAN_LEBAR_SUNGAI_MIN_M:.0f} m; diganti otomatis bila data_osm/jembatan_osm.json tersedia")
jembatan_besar = np.array([jembatan_besar_baris[p[1]] for p in nilai_pasangan])

# Jalur evakuasi resmi: >= 80% titik sampel ruas (5 titik) berada dekat jalur BPBD.
fraksi = np.array([0.1, 0.3, 0.5, 0.7, 0.9])
sampel_titik = np.concatenate([shapely.line_interpolate_point(garis_ruas, f, normalized=True) for f in fraksi])
dekat = pohon_jalur.query(sampel_titik, predicate="dwithin", distance=JALUR_RESMI_JARAK_M)
titik_dekat = np.zeros(len(sampel_titik), dtype=bool)
titik_dekat[np.unique(dekat[0])] = True
jalur_resmi = titik_dekat.reshape(len(fraksi), -1).mean(axis=0) >= 0.8
print(f"      Ruas tb_edges: {len(edge_rows):,} | bertag jembatan: {len(baris_tag):,} | jembatan > {JEMBATAN_MIN_M:.0f} m: "
      f"{jembatan_besar_baris.sum():,} | pasangan simpul unik: {len(kunci_arr):,} | di jalur evakuasi resmi: {jalur_resmi.sum():,}")
print(f"      Sumber jembatan: {SUMBER_JEMBATAN}")

# Dua arah untuk setiap ruas.
src = np.concatenate([kunci_arr[:, 0], kunci_arr[:, 1]])
dst = np.concatenate([kunci_arr[:, 1], kunci_arr[:, 0]])
waktu_riil = np.concatenate([menit(panjang_arr)] * 2)
lewat_jembatan = np.concatenate([jembatan_besar] * 2)
di_jalur_resmi = np.concatenate([jalur_resmi] * 2)
mendekat = (d_pantai[src] - d_pantai[dst]) > TOLERANSI_MENDEKAT_PANTAI_M
biaya = (waktu_riil
         * np.where(mendekat, PENALTI_MENDEKAT_PANTAI, 1.0)
         * np.where(di_jalur_resmi, JALUR_RESMI_FAKTOR, 1.0)
         + BOBOT_PER_METER_MENDEKAT_PANTAI * menit(np.maximum(d_pantai[src] - d_pantai[dst], 0.0)))

# Matriks transpose: Dijkstra dari tujuan pada graf terbalik = biaya dari setiap node MENUJU tujuan.
# Predecessor pada graf terbalik = node berikutnya (next hop) pada rute asli.
# W_tanpa: tanpa jembatan > 10 m (dipakai lebih dulu). W_dengan: jembatan boleh, berpenalti (cadangan).
tanpa = ~lewat_jembatan
W_tanpa = csr_matrix((biaya[tanpa], (dst[tanpa], src[tanpa])), shape=(N, N))
W_dengan = csr_matrix((biaya * np.where(lewat_jembatan, PENALTI_JEMBATAN, 1.0), (dst, src)), shape=(N, N))
# Biaya tambahan rute cadangan lewat jembatan, agar selalu kalah dari tujuan mana pun tanpa jembatan.
BIAYA_CADANGAN_JEMBATAN = 1e6


def pohon_rute(sumber_idx, min_only=False):
    """(biaya, next_hop[, asal]) per tujuan; next_hop[n] = node berikutnya dari n menuju tujuan.
    Rute tanpa jembatan > 10 m dipakai bila ada; selain itu rute lewat jembatan (cadangan) dengan biaya
    tambahan. Rantai gabungan tidak bisa berputar: begitu masuk simpul yang punya rute tanpa jembatan,
    seluruh sisa rantainya juga tanpa jembatan."""
    kw = dict(directed=True, indices=sumber_idx, return_predecessors=True, min_only=min_only)
    hasil_t = dijkstra(W_tanpa, **kw)
    hasil_d = dijkstra(W_dengan, **kw)
    pakai_tanpa = np.isfinite(hasil_t[0])
    biaya_g = np.where(pakai_tanpa, hasil_t[0], hasil_d[0] + BIAYA_CADANGAN_JEMBATAN)
    pred_g = np.where(pakai_tanpa, hasil_t[1], hasil_d[1])
    if min_only:
        return biaya_g, pred_g, np.where(pakai_tanpa, hasil_t[2], hasil_d[2])
    return biaya_g, pred_g


def akumulasi_riil_baris(next_hop):
    """Waktu tempuh riil (menit, tanpa penalti) & flag lewat jembatan > 10 m sepanjang pohon rute (pointer jumping)."""
    valid = next_hop >= 0
    w = np.zeros(len(next_hop))
    b = np.zeros(len(next_hop), dtype=bool)
    if valid.any():
        s_idx = np.flatnonzero(valid)
        w[s_idx] = waktu_edge_vec(s_idx, next_hop[s_idx])
        b[s_idx] = jembatan_edge_vec(s_idx, next_hop[s_idx])
    ar = np.arange(len(next_hop))
    ptr = np.where(valid, next_hop, ar)
    while True:
        w = w + np.where(ptr != ar, w[ptr], 0.0)
        b = b | b[ptr]
        ptr_baru = ptr[ptr]
        if np.array_equal(ptr_baru, ptr):
            return w, b
        ptr = ptr_baru


# Lookup vektor waktu/jembatan per ruas berarah (CSR berindeks (src, dst)).
_W_riil = csr_matrix((waktu_riil, (src, dst)), shape=(N, N))
_W_jemb = csr_matrix((lewat_jembatan.astype(np.int8), (src, dst)), shape=(N, N))


def waktu_edge_vec(a, b):
    return np.asarray(_W_riil[a, b]).ravel()


def jembatan_edge_vec(a, b):
    return np.asarray(_W_jemb[a, b]).ravel().astype(bool)


def eta_tabel(eta_riil_menit):
    """ETA yang ditulis ke kolom aplikasi, dikonversi ke laju tabel 1,2 m/s (kontrak §2.1)."""
    return eta_riil_menit * KECEPATAN_JALAN_MS / KECEPATAN_TABEL_MS


def arah_boleh(d_tujuan, x_tujuan, y_tujuan, idx_asal):
    """Syarat arah K-B1: tujuan menjauh dari pantai (rasio > sin 15 derajat) atau <= 100 m dari asal.
    Mendukung broadcasting, misalnya tujuan (K x 1) terhadap asal (N,)."""
    jarak = np.hypot(x_node[idx_asal] - x_tujuan, y_node[idx_asal] - y_tujuan)
    with np.errstate(divide="ignore", invalid="ignore"):
        rasio = (d_tujuan - d_pantai[idx_asal]) / jarak
    return (jarak <= ARAH_JARAK_DEKAT_M) | (rasio > ARAH_MIN_SIN)


def jalur(n, next_hop):
    path = [n]
    while next_hop[path[-1]] >= 0:
        path.append(int(next_hop[path[-1]]))
    return path


def mendekat_pantai_m(path):
    """Seberapa jauh (m) rute pernah lebih dekat ke pantai daripada titik awalnya (0 = tidak pernah)."""
    return float(d_pantai[path[0]] - d_pantai[path].min())


# ==============================================================================
# 4. FASILITAS TES & TEA (BPBD 2025) + VERIFIKASI 2019
# ==============================================================================
langkah("[4/9] Memuat TES/TEA BPBD dan verifikasi BPBD 2019...")
fas = gpd.read_file(FILE_TES_TEA).to_crs(CRS_METER)
jumlah_awal = len(fas)
fas = fas[fas.geometry.notna() & fas["Jns_fasili"].isin(["TES", "TEA"])].copy()
fas["wkt"] = fas.geometry.to_wkt()
fas = fas.drop_duplicates(subset=["Nama_Fasum", "Jns_fasili", "wkt"]).copy()
fas["Nama_Fasum"] = fas["Nama_Fasum"].astype(str).str.strip()
fas["kapasitas_bpbd"] = pd.to_numeric(fas["Kapasitas"], errors="coerce")
fas["koordinat_sumber"] = "BPBD 2025 (2_TES_TEA_Padang.shp)"
fas["nama_geokode"] = None
# Bangunan daftar resmi BPBD yang tidak ada di data 2025 tetapi lokasinya ditemukan di OSM (nama & jalan cocok)
# ditambahkan sebagai TES. ID-nya diberi setelah ID titik 2025 agar ID lama tidak bergeser.
geokode = pd.read_csv(FILE_GEOKODE_BPBD, dtype=str).fillna("") if os.path.exists(FILE_GEOKODE_BPBD) else pd.DataFrame()
if len(geokode):
    baru_geo = geokode[geokode["hasil"] == "baru_cocok"]
    if len(baru_geo):
        tambah = gpd.GeoDataFrame({"Nama_Fasum": baru_geo["nama_bpbd"].str.strip(), "Jns_fasili": "TES",
                                   "kapasitas_bpbd": np.nan, "kelurahan": "", "Kecamatan": "",
                                   "koordinat_sumber": "OSM " + baru_geo["osm"] + " (geokode daftar resmi BPBD, perlu verifikasi)",
                                   "nama_geokode": baru_geo["nama_bpbd"].str.strip()},
                                  geometry=gpd.points_from_xy(baru_geo["lon"].astype(float), baru_geo["lat"].astype(float)),
                                  crs="EPSG:4326").to_crs(CRS_METER)
        fas = pd.concat([fas, tambah], ignore_index=True)
fas = gpd.sjoin(fas, gdf_kel, how="left", predicate="within").drop(columns="index_right")
fas["di_kota"] = fas["KEL"].notna()
fas["KEL"] = fas["KEL"].fillna(fas["kelurahan"].map(norm_kel))
fas["KEC"] = fas["KEC"].fillna(fas["Kecamatan"].map(norm_kel))
print(f"      Titik sumber: {jumlah_awal} | setelah buang duplikat persis + geokode daftar resmi BPBD: {len(fas)} "
      f"(TES {(fas['Jns_fasili'] == 'TES').sum()}, TEA {(fas['Jns_fasili'] == 'TEA').sum()})")

# Daftar verifikasi 2019: jumlah lantai & status potensial.
v19 = pd.read_excel(FILE_SHELTER_2019, sheet_name="TES (verifikasi)", header=None)
rows19, status = [], None
for _, r in v19.iterrows():
    kepala = str(r[1])
    if kepala.startswith("I. "):
        status = "potensial"
    elif kepala.startswith("II. "):
        status = "tidak potensial"
    elif status and pd.notna(r[2]) and str(r[1]).strip().isdigit():
        angka = [int(a) for a in re.findall(r"\d+", str(r[5]))]
        rows19.append({"nama19": str(r[2]).strip(), "lantai19": max(angka) if angka else None,
                       "kapasitas19": pd.to_numeric(r[7], errors="coerce"),
                       "status19": status, "ket19": r[10] if pd.notna(r[10]) else ""})
df19 = pd.DataFrame(rows19)
df19["norm"] = df19["nama19"].map(norm_nama)

# Daftar resmi BPBD (sheet "TES OK": 3 shelter + 59 bangunan potensial hasil Bidang RR dengan 5 parameter).
# Inilah "data BPBD" (masukan B2); TES yang cocok diberi sumber BPBD, selebihnya hasil digitasi
# Kelurahan Tangguh / latihan 2025 diberi sumber WARGA (lapis "Kesepakatan warga", K-B5).
vok = pd.read_excel(FILE_SHELTER_2019, sheet_name="TES OK", header=None)
rows_ok, status = [], None
for _, r in vok.iterrows():
    kepala = str(r[1])
    if kepala.startswith("I. "):
        status = "shelter"
    elif kepala.startswith("II. "):
        status = "potensial"
    elif status and pd.notna(r[2]) and str(r[1]).strip().isdigit():
        angka = [int(a) for a in re.findall(r"\d+", str(r[5]))]
        rows_ok.append({"nama_ok": str(r[2]).strip(), "alamat_ok": str(r[3]).strip() if pd.notna(r[3]) else "",
                        "status_ok": status, "lantai_ok": max(angka) if angka else None,
                        "kapasitas_ok": pd.to_numeric(r[7], errors="coerce")})
df_ok = pd.DataFrame(rows_ok)
df_ok["norm"] = df_ok["nama_ok"].map(norm_nama)


def cocokkan_2019(nama, daftar=df19):
    n = norm_nama(nama)
    angka = re.findall(r"\d+", n)
    # Nomor sekolah/gedung harus sama persis (SMPN 36 bukan SMPN 3).
    calon = daftar[daftar["norm"].map(lambda m: re.findall(r"\d+", m) == angka)]
    if calon.empty:
        return None
    skor = calon["norm"].map(lambda m: difflib.SequenceMatcher(None, n, m).ratio())
    j = skor.idxmax()
    return calon.loc[j] if skor[j] >= AMBANG_KEMIRIPAN_NAMA else None


info19 = [cocokkan_2019(n) if t == "TES" else None for n, t in zip(fas["Nama_Fasum"], fas["Jns_fasili"])]
fas["lantai_2019"] = [r["lantai19"] if r is not None else None for r in info19]
fas["status_2019"] = [r["status19"] if r is not None else None for r in info19]
fas["nama_2019"] = [r["nama19"] if r is not None else None for r in info19]
fas["kapasitas_2019"] = [r["kapasitas19"] if r is not None else np.nan for r in info19]
info_ok = [cocokkan_2019(n, df_ok) if t == "TES" else None for n, t in zip(fas["Nama_Fasum"], fas["Jns_fasili"])]
ok_by_nama = {r.nama_ok: r for r in df_ok.itertuples()}
# Titik hasil geokode langsung terhubung ke baris daftar resmi asalnya.
info_ok = [ok_by_nama[g]._asdict() if g else r for g, r in zip(fas["nama_geokode"], info_ok)]
# TES 2025 yang ternyata bangunan daftar resmi BPBD dengan nama lain (titik geokode <= 100 m).
jumlah_tertaut = 0
if len(geokode):
    for g in geokode[geokode["hasil"] == "sudah_ada_di_data_2025"].itertuples():
        x, y = Transformer.from_crs("EPSG:4326", CRS_METER, always_xy=True).transform(float(g.lon), float(g.lat))
        jarak = fas.geometry.distance(shapely.Point(x, y)).where(fas["Jns_fasili"] == "TES")
        j = jarak.idxmin()
        if jarak[j] <= JARAK_MAKS_GEOKODE_M and info_ok[j] is None:
            info_ok[j] = ok_by_nama[g.nama_bpbd]._asdict()
            jumlah_tertaut += 1
fas["nama_bpbd_ok"] = [r["nama_ok"] if r is not None else None for r in info_ok]
fas["lantai_ok"] = [r["lantai_ok"] if r is not None else None for r in info_ok]
fas["kapasitas_ok"] = [r["kapasitas_ok"] if r is not None else np.nan for r in info_ok]
fas["sumber"] = np.where(fas["nama_bpbd_ok"].notna(), "BPBD", "WARGA")
print(f"      Daftar resmi BPBD 2019: {fas['nama_bpbd_ok'].notna().sum()} TES tertaut (nama: "
      f"{fas['nama_bpbd_ok'].notna().sum() - jumlah_tertaut - fas['nama_geokode'].notna().sum()}, titik sama dengan nama lain: "
      f"{jumlah_tertaut}, titik baru dari geokode OSM: {fas['nama_geokode'].notna().sum()})")
# Jumlah lantai terbaik yang diketahui (daftar resmi, lalu verifikasi 2019).
fas["lantai"] = pd.to_numeric(fas["lantai_ok"], errors="coerce").fillna(pd.to_numeric(fas["lantai_2019"], errors="coerce"))

# Jejak bangunan RTRW yang memuat (atau terdekat <= 25 m dari) titik TES.
idx_fas, idx_bgn = pohon_bangunan.query_nearest(fas.geometry.values, max_distance=JARAK_MAKS_JEJAK_BANGUNAN_M, all_matches=False)
fas["luas_jejak_m2"] = np.nan
fas.iloc[idx_fas, fas.columns.get_loc("luas_jejak_m2")] = luas_bangunan[idx_bgn]

x_fas, y_fas = fas.geometry.x.to_numpy(), fas.geometry.y.to_numpy()
fas["indeks_bahaya"] = sampel_bahaya(x_fas, y_fas)
fas["d_pantai_m"] = shapely.distance(fas.geometry.values, laut)
fas["x_m"], fas["y_m"] = x_fas, y_fas

# Kelayakan untuk routing.
fas["dipakai"] = 1
fas["alasan_tidak_dipakai"] = ""
# TES keluar bila verifikasi BPBD 2019 menilainya "tidak potensial" (penilaian BPBD, yang sudah mencakup
# bangunan 2 lantai). Pencocokan 2019 mensyaratkan nomor gedung sama persis.
tes_tak_layak = (fas["Jns_fasili"] == "TES") & (fas["status_2019"] == "tidak potensial")
fas.loc[tes_tak_layak, ["dipakai", "alasan_tidak_dipakai"]] = [0, "Verifikasi BPBD 2019: tidak potensial"]
_zona_tegas = shapely.union_all([zona_krb, zona_peta_evakuasi.buffer(-TOLERANSI_DIGITASI_M)]).intersection(daratan)
tea_di_landaan = (fas["Jns_fasili"] == "TEA") & shapely.intersects(_zona_tegas, shapely.points(x_fas, y_fas))
fas.loc[tea_di_landaan, "dipakai"] = 0
fas.loc[tea_di_landaan, "alasan_tidak_dipakai"] = np.where(
    shapely.intersects(zona_krb.intersection(daratan), shapely.points(x_fas, y_fas))[tea_di_landaan.to_numpy()],
    "TEA berada di dalam area landaan tsunami (raster KRB)", "TEA berada di dalam zona merah (peta evakuasi BPBD)")
# Syarat H-1: semua titik berada di Kota Padang (batas kelurahan BPBD).
luar_kota = ~fas["di_kota"] & (fas["dipakai"] == 1)
fas.loc[luar_kota, ["dipakai", "alasan_tidak_dipakai"]] = [0, "Di luar batas Kota Padang"]

# Kapasitas TES berurutan: BPBD 2025 -> daftar resmi BPBD 2019 -> verifikasi BPBD 2019 -> estimasi jejak
# bangunan -> median TES BPBD. Estimasi hanya dipakai engine untuk penugasan (opsi A); kolom tb_tes.kapasitas
# berisi angka dari data BPBD saja dan KOSONG bila tidak ada (kontrak §2.1: nilai bawaan tidak dipakai lagi).
# TEA tidak dibatasi kapasitas saat routing.
is_tes = fas["Jns_fasili"] == "TES"
median_tes = fas.loc[is_tes, "kapasitas_bpbd"].median()
fas["kapasitas"] = fas["kapasitas_bpbd"]
fas["kapasitas_sumber"] = np.where(fas["kapasitas_bpbd"].notna(), "BPBD 2025", "")

isi_ok = is_tes & fas["kapasitas"].isna() & fas["kapasitas_ok"].notna()
fas.loc[isi_ok, "kapasitas"] = fas.loc[isi_ok, "kapasitas_ok"]
fas.loc[isi_ok, "kapasitas_sumber"] = "BPBD 2019 (daftar resmi)"

isi_2019 = is_tes & fas["kapasitas"].isna() & fas["kapasitas_2019"].notna()
fas.loc[isi_2019, "kapasitas"] = fas.loc[isi_2019, "kapasitas_2019"]
fas.loc[isi_2019, "kapasitas_sumber"] = "BPBD 2019 (verifikasi)"

bukit = fas["Nama_Fasum"].str.contains(r"^(?:Bukit|Gunung)", case=False)
isi_jejak = is_tes & fas["kapasitas"].isna() & fas["luas_jejak_m2"].notna() & ~bukit
lantai = fas["lantai"].fillna(LANTAI_ASUMSI)
lantai_aman = (lantai - LANTAI_TERENDAM).clip(lower=1)
fas.loc[isi_jejak, "kapasitas"] = (fas["luas_jejak_m2"] * lantai_aman / M2_PER_ORANG).round()[isi_jejak]
fas.loc[isi_jejak, "kapasitas_sumber"] = "estimasi (jejak bangunan RTRW)"

kosong_tes = is_tes & fas["kapasitas"].isna()
fas.loc[kosong_tes, "kapasitas"] = median_tes
fas.loc[kosong_tes, "kapasitas_sumber"] = "estimasi (median TES BPBD)"
kosong_tea = (fas["Jns_fasili"] == "TEA") & fas["kapasitas"].isna()
fas.loc[kosong_tea, "kapasitas"] = 0.0
fas.loc[kosong_tea, "kapasitas_sumber"] = "tidak tersedia"
fas["kapasitas_data"] = np.where(fas["kapasitas_sumber"].str.startswith("BPBD"), fas["kapasitas"], np.nan)

# ID stabil: titik data 2025 diurutkan seperti sebelumnya; titik geokode menyusul dengan nomor berikutnya.
fas["_geo"] = fas["nama_geokode"].notna()
fas = fas.sort_values(["_geo", "Jns_fasili", "KEC", "KEL", "Nama_Fasum"]).reset_index(drop=True)
fas["facility_id"] = (fas["Jns_fasili"] + "_" + (fas.groupby("Jns_fasili").cumcount() + 1).astype(str).str.zfill(3))
fas = fas.sort_values(["Jns_fasili", "facility_id"]).reset_index(drop=True)

# Nama unik (syarat H-1). Dikerjakan setelah ID dibuat agar ID fasilitas lain tidak bergeser.
fas["nama_bpbd"] = fas["Nama_Fasum"]
# a) Nama & jenis sama dan berjarak <= GABUNG_JARAK_M: titik ganda untuk tempat yang sama, digabung.
#    Wakilnya titik berkapasitas BPBD 2025 (ID terkecil); kapasitasnya diambil yang terbesar dari BPBD 2025.
jumlah_digabung = 0
for _, grup in fas[fas["dipakai"] == 1].groupby([fas["Jns_fasili"], fas["Nama_Fasum"].str.lower()]):
    if len(grup) < 2:
        continue
    urut = grup.assign(_bpbd=grup["kapasitas_sumber"] != "BPBD 2025").sort_values(["_bpbd", "facility_id"])
    sisa = list(urut.index)
    while sisa:
        wakil = sisa.pop(0)
        dekat = [j for j in sisa if fas.geometry[wakil].distance(fas.geometry[j]) <= GABUNG_JARAK_M]
        if not dekat:
            continue
        kap_bpbd = fas.loc[[wakil] + dekat].query("kapasitas_sumber == 'BPBD 2025'")["kapasitas"]
        if len(kap_bpbd):
            fas.loc[wakil, ["kapasitas", "kapasitas_sumber", "kapasitas_data"]] = [kap_bpbd.max(), "BPBD 2025", kap_bpbd.max()]
        for j in dekat:
            jarak = fas.geometry[wakil].distance(fas.geometry[j])
            fas.loc[j, ["dipakai", "alasan_tidak_dipakai"]] = [
                0, f"Digabung ke {fas.at[wakil, 'facility_id']} (nama sama, berjarak {jarak:.0f} m)"]
            sisa.remove(j)
            jumlah_digabung += 1
# b) TES & TEA bernama sama (gedung dan halamannya): nama TEA diberi keterangan.
pakai = fas["dipakai"] == 1
kunci_nama = fas["Nama_Fasum"].str.lower()
nama_tes_aktif = set(kunci_nama[pakai & (fas["Jns_fasili"] == "TES")])
ganda_tea = pakai & (fas["Jns_fasili"] == "TEA") & kunci_nama.isin(nama_tes_aktif)
fas.loc[ganda_tea, "Nama_Fasum"] = fas.loc[ganda_tea, "Nama_Fasum"] + " (area evakuasi)"
# c) Nama sama di lokasi berbeda: tambahkan kelurahan, lalu nomor urut bila masih sama.
for tambahan in ("kelurahan", "nomor"):
    kunci_nama = fas["Nama_Fasum"].str.lower()
    ganda = pakai & kunci_nama.isin(kunci_nama[pakai][kunci_nama[pakai].duplicated()])
    for _, grup in fas[ganda].groupby(kunci_nama[ganda]):
        for urutan, (j, r) in enumerate(grup.sort_values("facility_id").iterrows(), start=1):
            fas.at[j, "Nama_Fasum"] = (f"{r.Nama_Fasum} ({judul(r.KEL)})" if tambahan == "kelurahan"
                                       else f"{r.Nama_Fasum} {urutan}")
nama_aktif = fas.loc[fas["dipakai"] == 1, "Nama_Fasum"].str.lower()
assert not nama_aktif.duplicated().any(), "Masih ada nama fasilitas ganda"
print(f"      Nama unik: {jumlah_digabung} titik ganda digabung, {ganda_tea.sum()} nama TEA diberi keterangan, "
      f"{(fas['Nama_Fasum'] != fas['nama_bpbd']).sum() - ganda_tea.sum()} nama dibedakan dengan kelurahan/nomor")

# Snap ke node terdekat.
tree = cKDTree(np.column_stack([x_node, y_node]))
jarak_snap, idx_snap = tree.query(np.column_stack([fas.geometry.x, fas.geometry.y]))
fas["node_idx"] = idx_snap
fas["snap_dist_m"] = jarak_snap
fas["akses_menit"] = menit(jarak_snap)
lonlat = gpd.GeoSeries(fas.geometry, crs=CRS_METER).to_crs("EPSG:4326")
fas["lon"], fas["lat"] = lonlat.x.to_numpy(), lonlat.y.to_numpy()

print(f"      TES dikeluarkan (verifikasi 2019): {tes_tak_layak.sum()} | TEA dikeluarkan (di landaan): {tea_di_landaan.sum()}")
print(f"      Kapasitas TES: " + ", ".join(f"{k} {v}" for k, v in fas.loc[fas['Jns_fasili'] == 'TES', 'kapasitas_sumber'].value_counts().items()))

# ==============================================================================
# 5. RUTE KE TES & TEA (REVERSE DIJKSTRA + SYARAT ARAH + JEMBATAN SEBAGAI CADANGAN)
# ==============================================================================
langkah("[5/9] Menghitung rute ke TES & TEA...")
aktif = fas[fas["dipakai"] == 1].reset_index(drop=True)
semua_node = np.arange(N)


def hitung_kandidat(sub):
    """Matriks biaya & ETA riil (K x N) dari setiap node ke setiap fasilitas di sub, setelah syarat arah."""
    node_unik, inv = np.unique(sub["node_idx"].to_numpy(), return_inverse=True)
    biaya_u, pred_u = pohon_rute(node_unik)
    eta_u = np.empty_like(biaya_u)
    jemb_u = np.zeros(biaya_u.shape, dtype=bool)
    for r in range(len(node_unik)):
        eta_u[r], jemb_u[r] = akumulasi_riil_baris(pred_u[r])
    akses = sub["akses_menit"].to_numpy()[:, None]
    biaya_k = biaya_u[inv] + akses
    eta_k = eta_u[inv] + akses
    # Aturan mutlak (K-B1): tujuan harus menjauh dari pantai, tidak boleh mendekat maupun sejajar.
    boleh = arah_boleh(sub["d_pantai_m"].to_numpy()[:, None], sub["x_m"].to_numpy()[:, None],
                       sub["y_m"].to_numpy()[:, None], semua_node[None, :])
    biaya_k = np.where(boleh & np.isfinite(biaya_k), biaya_k, INF)
    return biaya_k, eta_k, pred_u, inv, jemb_u


def urutan_kandidat(biaya_k, eta_k, d_k):
    """Urutan kandidat per node (indeks baris K x N, kolom per node) menurut aturan "terjauh dari pantai":
    di antara tujuan yang terjangkau <= BATAS_WAKTU_MENIT (riil) dipilih yang paling jauh dari pantai;
    tujuan yang tidak sempat menyusul, urut biaya (tercepat). Rute tanpa jembatan > 10 m tetap selalu
    didahulukan dari rute cadangan lewat jembatan. Kandidat tak lolos syarat arah (biaya INF) di akhir."""
    sempat = eta_k <= BATAS_WAKTU_MENIT
    tingkat = np.where(np.isfinite(biaya_k), 2 * (biaya_k >= BIAYA_CADANGAN_JEMBATAN) + ~sempat, 9)
    sekunder = np.where(sempat, -np.broadcast_to(d_k, biaya_k.shape), biaya_k)
    return np.lexsort((sekunder, tingkat), axis=0)


tes = aktif[aktif["Jns_fasili"] == "TES"].reset_index(drop=True)
tea = aktif[aktif["Jns_fasili"] == "TEA"].reset_index(drop=True)
biaya_tes, eta_tes, pred_tes, inv_tes, jemb_tes = hitung_kandidat(tes)
biaya_tea, eta_tea, pred_tea, inv_tea, jemb_tea = hitung_kandidat(tea)

# Peringkat TES (3 nama berbeda) per node; rank 2 dan 3 dibiarkan kosong bila tidak ada (kontrak §2.1).
# Rank 1 = TES terjauh dari pantai yang masih terjangkau <= 20 menit (urutan_kandidat).
# Catatan kompatibilitas: kolom rank_X_tes berisi NAMA gedung (unik), bukan tes_id.
nama_tes = tes["Nama_Fasum"].to_numpy()
urut_tes = urutan_kandidat(biaya_tes, eta_tes, tes["d_pantai_m"].to_numpy()[:, None])
route_rows, rank1_tes = [], np.full(N, -1)
rank_tes = {}  # n -> [(indeks TES, eta riil)] untuk penugasan kapasitas
rank1_jembatan = np.zeros(N, dtype=bool)
rank1_mendekat = np.zeros(N)
# Rute TES hanya untuk node zona merah: warga di zona aman tidak perlu evakuasi vertikal.
for n in np.flatnonzero(is_safe == 0):
    pilihan = []
    for k in urut_tes[:, n]:
        if not np.isfinite(biaya_tes[k, n]):
            break
        pilihan.append(k)
        if len(pilihan) == 3:
            break
    if not pilihan:
        continue
    rank1_tes[n] = pilihan[0]
    rank_tes[n] = [(k, float(eta_tes[k, n])) for k in pilihan]
    baris = [int(node_ids[n])]
    for r, k in enumerate(pilihan):
        path = jalur(n, pred_tes[inv_tes[k]])
        if r == 0:
            rank1_mendekat[n] = mendekat_pantai_m(path)
        baris += [nama_tes[k], ",".join(str(node_ids[p]) for p in path), round(float(eta_tabel(eta_tes[k, n])), 2)]
    baris += [None, None, None] * (3 - len(pilihan))
    rank1_jembatan[n] = jemb_tes[inv_tes[pilihan[0]], n]
    route_rows.append(tuple(baris))

# TEA utama & alternatif menurut urutan yang sama dengan TES (alternatif = TEA utama bila hanya ada satu
# yang memenuhi syarat). Kolom nearest_tea_id berisi TEA utama, yang tidak selalu paling dekat.
urut_tea = urutan_kandidat(biaya_tea, eta_tea, tea["d_pantai_m"].to_numpy()[:, None])
tea_route_rows, tea_r1, tea_r2 = [], np.full(N, -1), np.full(N, -1)
for n in range(N):
    k1 = urut_tea[0, n]
    if not np.isfinite(biaya_tea[k1, n]):
        continue
    k2 = urut_tea[1, n] if len(tea) > 1 and np.isfinite(biaya_tea[urut_tea[1, n], n]) else k1
    tea_r1[n], tea_r2[n] = k1, k2
    tea_route_rows.append((int(node_ids[n]), tea.at[k1, "facility_id"], tea.at[k2, "facility_id"]))


def tandai_rantai(next_hop, asal_mask):
    """Semua node yang dilalui rantai next_hop dari node-node asal (penelusuran pointer secara vektor)."""
    tanda = asal_mask.copy()
    while True:
        lanjut = next_hop[np.flatnonzero(tanda & (next_hop >= 0))]
        baru = tanda.copy()
        baru[lanjut] = True
        if np.array_equal(baru, tanda):
            return tanda
        tanda = baru


# tb_tea_next: transisi node untuk semua jalur r1/r2.
tea_next_rows = []
for k in range(len(tea)):
    nh = pred_tea[inv_tea[k]]
    tanda = tandai_rantai(nh, (tea_r1 == k) | (tea_r2 == k))
    for n in np.flatnonzero(tanda & (nh >= 0)):
        tea_next_rows.append((tea.at[k, "facility_id"], int(node_ids[n]), int(node_ids[nh[n]])))
print(f"      tb_routes: {len(route_rows):,} node (rank 2 kosong: {sum(r[4] is None for r in route_rows):,}, "
      f"rank 3 kosong: {sum(r[7] is None for r in route_rows):,}) | tb_tea_routes: {len(tea_route_rows):,} | "
      f"tb_tea_next: {len(tea_next_rows):,}")

# ==============================================================================
# 6. RUTE KE ZONA AMAN (KANTONG AMAN DIKELUARKAN + SYARAT ARAH PER WARGA)
# ==============================================================================
langkah("[6/9] Menghitung rute ke zona aman...")
# Kantong aman: bagian zona hijau (darat kota di luar zona merah) yang < LUAS_MIN_ZONA_AMAN_HA dan seluruh
# tepinya berbatasan dengan zona merah. Bagian yang menyentuh pantai atau batas luar kota tidak dihitung
# kantong (aturan arah yang menyaringnya). Dihitung dari poligon gabungan, bukan raster, karena zona merah
# kini juga berasal dari peta evakuasi.
_dekat_merah_k = zona_merah.buffer(1.0)
kantong = [p for p in shapely.get_parts(kota_darat.difference(zona_merah))
           if p.area < LUAS_MIN_ZONA_AMAN_HA * 1e4 and p.boundary.difference(_dekat_merah_k).length < 1.0]
kantong_geom = shapely.union_all(kantong) if kantong else shapely.Polygon()
kantong_node = shapely.intersects(kantong_geom, titik_node) & (is_safe == 1)
tujuan_aman = (is_safe == 1) & ~kantong_node
print(f"      Kantong aman (< {LUAS_MIN_ZONA_AMAN_HA:.0f} ha, dikelilingi zona merah): {len(kantong):,} "
      f"({kantong_geom.area / 1e4:,.0f} ha) | node di kantong (bukan tujuan): {kantong_node.sum():,}")

# 6a. tb_safe_routes / tb_safe_next: satu pohon global untuk SEMUA node. Dipakai aplikasi untuk
#     safe_eta = 0 (penanda tujuan zona hijau, kontrak §2.1) dan kompatibilitas; tidak menjamin syarat arah.
safe_idx = np.flatnonzero(tujuan_aman)
biaya_aman, pred_aman, asal_aman = pohon_rute(safe_idx, min_only=True)
eta_aman, jemb_aman = akumulasi_riil_baris(pred_aman)
safe_route_rows, safe_next_rows = [], []


def nama_zona_aman(s):
    return f"Zona Aman - {judul(kel_node[s])}" if kel_node[s] else "Zona Aman"


# Node zona merah yang tujuan pohon global-nya tidak lolos syarat arah tidak diberi baris, supaya tabel ini
# tidak pernah menawarkan rute ke arah pantai; navigasinya lewat tb_safe_routes_v2 (atau TES/TEA).
ada_aman = np.isfinite(biaya_aman)
s_aman = np.where(ada_aman, asal_aman, 0)
lolos_arah = (is_safe == 1) | arah_boleh(d_pantai[s_aman], x_node[s_aman], y_node[s_aman], np.arange(N))
simpan_aman = ada_aman & lolos_arah
for n in np.flatnonzero(simpan_aman):
    s = int(asal_aman[n])
    safe_route_rows.append((int(node_ids[n]), int(node_ids[s]), nama_zona_aman(s), round(float(eta_tabel(eta_aman[n])), 2)))
for n in np.flatnonzero(tandai_rantai(pred_aman, simpan_aman) & (pred_aman >= 0)):
    safe_next_rows.append((int(node_ids[n]), int(node_ids[pred_aman[n]])))

# 6b. tb_safe_routes_v2 / tb_safe_next_v2 (navigasi zona aman per warga): untuk tiap node merah dipilih
#     titik zona aman (bukan kantong) yang PALING JAUH dari pantai di antara yang sempat <= 15 menit riil (K-B6)
#     lewat rute yang dipakai (biaya terkecil) dan lolos syarat arah K-B1, jadi warga terus masuk sedalam
#     mungkin ke zona hijau. Bila tidak ada yang sempat, dipakai titik yang tercepat dicapai dan lolos syarat
#     arah (selalu titik batas zona). Rute tanpa jembatan > 10 m tetap didahulukan. Rantainya disimpan
#     per titik tujuan (kolom kelompok = nomor tujuan), sama seperti tb_tea_next per TEA.
merah_idx = np.flatnonzero(is_safe == 0)
aman_idx = np.flatnonzero(tujuan_aman)
# Dijkstra MAJU dari node merah (graf asli) memberi rute biaya terkecil ke semua titik zona aman sekaligus.
Wf_tanpa, Wf_dengan = W_tanpa.T.tocsr(), W_dengan.T.tocsr()
_kunci_ruas = src.astype(np.int64) * N + dst
_urut_ruas = np.argsort(_kunci_ruas)
_kunci_ruas, _waktu_ruas = _kunci_ruas[_urut_ruas], waktu_riil[_urut_ruas]


def waktu_maju(pred):
    """Waktu riil (menit) dari node asal tiap baris ke semua node, sepanjang pohon predecessor Dijkstra maju."""
    k, n_ = pred.shape
    sah = pred >= 0
    kolom = np.broadcast_to(np.arange(n_), pred.shape)
    w = np.zeros(pred.shape)
    w[sah] = _waktu_ruas[np.searchsorted(_kunci_ruas, pred[sah].astype(np.int64) * N + kolom[sah])]
    geser = (np.arange(k, dtype=np.int64) * n_)[:, None]
    ptr = np.where(sah, pred + geser, kolom + geser).ravel()
    w = w.ravel()
    ar = np.arange(k * n_)
    while True:
        w = w + np.where(ptr != ar, w[ptr], 0.0)
        ptr_baru = ptr[ptr]
        if np.array_equal(ptr_baru, ptr):
            return w.reshape(k, n_)
        ptr = ptr_baru


tujuan_v2 = np.full(len(merah_idx), -1)
sempat_v2 = np.zeros(len(merah_idx), dtype=bool)
UKURAN_POTONG = 250
for awal in range(0, len(merah_idx), UKURAN_POTONG):
    potong = merah_idx[awal:awal + UKURAN_POTONG]
    boleh = arah_boleh(d_pantai[aman_idx][None, :], x_node[aman_idx][None, :], y_node[aman_idx][None, :], potong[:, None])
    belum = np.ones(len(potong), dtype=bool)
    for W_f in (Wf_tanpa, Wf_dengan):  # tingkat 1: tanpa jembatan; tingkat 2: lewat jembatan (cadangan)
        if not belum.any():
            break
        b, p = dijkstra(W_f, directed=True, indices=potong[belum], return_predecessors=True)
        t = waktu_maju(p)[:, aman_idx]
        b = np.where(boleh[belum], b[:, aman_idx], INF)
        ada = np.isfinite(b).any(axis=1)
        sempat = np.isfinite(b) & (t <= BATAS_SEMPAT_MENIT)
        ada_sempat = sempat.any(axis=1)
        # Bila tidak ada yang sempat: titik zona aman yang TERCEPAT dicapai lewat rute yang dipakai (selalu batas zona
        # hijau). Bukan yang biayanya termurah: biaya memuat penalti pantai, jadi bisa lebih lambat dari 20 menit
        # padahal ada batas lain yang terjangkau (107 simpang di 2026.10.16 awal).
        pilih = np.where(ada_sempat, np.argmax(np.where(sempat, d_pantai[aman_idx][None, :], -INF), axis=1),
                         np.argmin(np.where(np.isfinite(b), t, INF), axis=1))
        baris = np.flatnonzero(belum)
        tujuan_v2[awal + baris[ada]] = aman_idx[pilih[ada]]
        sempat_v2[awal + baris[ada]] = ada_sempat[ada]
        belum[baris[ada]] = False

eta_aman2 = np.full(N, np.nan)
jemb_aman2 = np.zeros(N, dtype=bool)
mendekat_aman2 = np.full(N, np.nan)
safe2_route_rows, safe2_next_rows = [], []
tujuan_dipakai = np.unique(tujuan_v2[tujuan_v2 >= 0])
for nomor, g in enumerate(tujuan_dipakai, start=1):
    asal = merah_idx[tujuan_v2 == g]
    _, p_g = pohon_rute(np.array([g]))
    p_g = p_g[0]
    tanda = np.zeros(N, dtype=bool)
    tanda[asal] = True
    tanda = tandai_rantai(p_g, tanda)
    for n in np.flatnonzero(tanda & (p_g >= 0)):
        safe2_next_rows.append((nomor, int(node_ids[n]), int(node_ids[p_g[n]])))
    for n in asal:
        path = np.array(jalur(n, p_g))
        eta_aman2[n] = waktu_edge_vec(path[:-1], path[1:]).sum()
        jemb_aman2[n] = jembatan_edge_vec(path[:-1], path[1:]).any()
        mendekat_aman2[n] = mendekat_pantai_m(list(path))
        safe2_route_rows.append((int(node_ids[n]), nomor, int(node_ids[g]), nama_zona_aman(g),
                                 round(float(eta_tabel(eta_aman2[n])), 2), round(float(d_pantai[g]), 1),
                                 round(mendekat_aman2[n], 1)))
safe2_route_rows.sort()
print(f"      tb_safe_routes: {len(safe_route_rows):,} (node merah dibuang karena tujuan global tak lolos arah: "
      f"{(ada_aman & ~lolos_arah).sum():,}) | tb_safe_next: {len(safe_next_rows):,}")
print(f"      tb_safe_routes_v2: {len(safe2_route_rows):,} dari {len(merah_idx):,} node merah ({sempat_v2.sum():,} ke titik "
      f"terjauh yang sempat <= {BATAS_SEMPAT_MENIT:.0f} menit; ETA pohon > batas: "
      f"{(eta_aman2[merah_idx[sempat_v2]] > BATAS_SEMPAT_MENIT + 1e-9).sum():,}) | titik tujuan: {len(tujuan_dipakai):,} | "
      f"tb_safe_next_v2: {len(safe2_next_rows):,}")

# ==============================================================================
# 7. DEMAND PENDUDUK (KRB 2023-2027) & PENUGASAN BERBASIS KAPASITAS
# ==============================================================================
langkah("[7/9] Mendistribusikan penduduk terpapar (KRB) dan menghitung porsi tujuan...")
krb = pd.read_excel(FILE_KRB_TABEL, sheet_name="KELURAHAN", header=None, skiprows=7)
krb = krb[krb[0].astype(str).str.upper() == "TSUNAMI"].copy()
krb["KEL"] = krb[2].map(norm_kel)
jiwa_kel = dict(zip(krb["KEL"], pd.to_numeric(krb[8], errors="coerce").fillna(0)))

# Sebaran dasimetrik: jiwa terpapar KRB per kelurahan dibagi menurut luas jejak bangunan RTRW yang berada
# di landaan KRB, lalu tiap bangunan ditempelkan ke node zona merah terdekat di kelurahan yang sama.
# Bangunan di zona merah tambahan dari peta evakuasi tidak tercakup tabel KRB, jadi penduduknya diperkirakan
# dengan kepadatan (jiwa per m2 bangunan) kelurahan yang sama, atau median kota bila kelurahan itu tanpa landaan KRB.
bx, by = shapely.get_x(pusat_bangunan.values), shapely.get_y(pusat_bangunan.values)
zona_krb_darat = zona_krb.intersection(daratan)
shapely.prepare(zona_krb_darat)
titik_bangunan = shapely.points(bx, by)
bangunan_merah = di_zona_merah(bx, by)
gdf_bm = gpd.GeoDataFrame({"luas": luas_bangunan[bangunan_merah],
                           "krb": shapely.intersects(zona_krb_darat, titik_bangunan[bangunan_merah])},
                          geometry=pusat_bangunan.values[bangunan_merah], crs=CRS_METER)
gdf_bm = gpd.sjoin(gdf_bm, gdf_kel[["KEL", "geometry"]], how="inner", predicate="within")
demand = np.zeros(N)
kel_tanpa_bangunan, kel_tanpa_node_merah = [], []


def sebar(kel, jiwa, b):
    """Sebar jiwa ke node zona merah kelurahan kel menurut luas bangunan b (rata bila tanpa bangunan)."""
    node_merah = np.flatnonzero((kel_node == kel) & (is_safe == 0))
    if len(node_merah) == 0:
        node_merah = np.flatnonzero(kel_node == kel)
        kel_tanpa_node_merah.append(kel)
    if len(node_merah) == 0 or jiwa <= 0:
        return
    if len(b) == 0:
        kel_tanpa_bangunan.append(kel)
        demand[node_merah] += jiwa / len(node_merah)
        return
    _, terdekat = cKDTree(np.column_stack([x_node[node_merah], y_node[node_merah]])).query(
        np.column_stack([b.geometry.x, b.geometry.y]))
    bobot = np.bincount(terdekat, weights=b["luas"].to_numpy(), minlength=len(node_merah))
    demand[node_merah] += jiwa * bobot / bobot.sum()


kepadatan = {}
for kel, jiwa in jiwa_kel.items():
    b = gdf_bm[(gdf_bm["KEL"] == kel) & gdf_bm["krb"]]
    if len(b) == 0:
        b = gdf_bm[gdf_bm["KEL"] == kel]
    if len(b):
        kepadatan[kel] = jiwa / b["luas"].sum()
    sebar(kel, jiwa, b)
kepadatan_median = float(np.median(list(kepadatan.values())))
jiwa_tambahan = {}
for kel, b in gdf_bm[~gdf_bm["krb"]].groupby("KEL"):
    if kel in jiwa_kel and not gdf_bm[(gdf_bm["KEL"] == kel) & gdf_bm["krb"]].empty:
        jiwa_tambahan[kel] = kepadatan[kel] * b["luas"].sum()
    elif kel not in jiwa_kel:
        jiwa_tambahan[kel] = kepadatan_median * b["luas"].sum()
    else:
        continue  # bangunan kelurahan ini sudah dipakai menyebar jiwa KRB
    sebar(kel, jiwa_tambahan[kel], b)
print(f"      Penduduk terpapar KRB: {sum(jiwa_kel.values()):,.0f} jiwa di {len(jiwa_kel)} kelurahan | tambahan di zona "
      f"peta evakuasi (perkiraan): {sum(jiwa_tambahan.values()):,.0f} jiwa di {len(jiwa_tambahan)} kelurahan | "
      f"terdistribusi: {demand.sum():,.0f} | bangunan di zona merah: {len(gdf_bm):,} | node berpenghuni: {(demand > 0).sum():,}")

# Porsi tujuan TES (model pergerakan kolektif berkapasitas; kontrak docs/kontrak_porsi_tujuan.md, pilihan A).
# Aturan yang sama dipakai aplikasi: pada t = 0 (dari simpang), bila TEA utama/alternatif atau titik zona hijau v2
# sempat <= BATAS_SEMPAT_MENIT, warga keluar zona (tanpa batas kapasitas, tidak membebani TES). Selain itu TES
# dipilih dari porsi di antara TES BERKAPASITAS TERCATAT yang sempat. Porsi dihitung serentak untuk seluruh simpang
# dengan program linear: minimum total jiwa x menit tempuh, beban tiap TES <= kapasitasnya. Jadi di antara TES
# yang sempat, pembagian mengutamakan waktu. Jiwa yang tidak tertampung ditaruh di TES sempat tercepat dan
# dicatat sebagai kelebihan (aplikasi tidak tahu keterisian). Hasil deterministik: tanpa bilangan acak; solusi
# seri dipecah dengan biaya 1e-6 menit per nomor urut TES.
#   - Simpang yang keluar zona pada t = 0 tetap diberi porsi TES CADANGAN (dari sisa kapasitas, sebanding sisa)
#     untuk saat waktu sudah berjalan; porsi ini tidak ikut beban model.
#   - TES tanpa kapasitas tercatat tidak diberi porsi, kecuali sebagai cadangan bagi simpang yang tidak punya TES
#     berkapasitas, TEA, atau zona hijau yang sempat (porsi 1 ke yang tercepat, kapasitas_tercatat = 0).
#   - Tidak ada TES yang sempat: porsi 1 ke TES tercepat.
#   - Rute lewat jembatan > 10 m hanya dipakai bila tidak ada kandidat tanpa jembatan di kelompok yang sama.
# Baris berporsi 0 = kandidat cadangan bila tujuan terhalang (urutan: porsi, lalu waktu).
from scipy.optimize import linprog
from scipy.sparse import coo_matrix

MAKS_BARIS_PORSI = 10
kap_tes_rec = tes["kapasitas_data"].to_numpy(dtype=float)
berkap = ~np.isnan(kap_tes_rec)
eta_keluar = np.full(N, INF)
_ada = np.flatnonzero(tea_r1 >= 0)
eta_keluar[_ada] = np.minimum(eta_tea[tea_r1[_ada], _ada], eta_tea[tea_r2[_ada], _ada])
eta_keluar = np.fmin(eta_keluar, np.where(np.isnan(eta_aman2), INF, eta_aman2))


def pilih_tanpa_jembatan(idx_k, n):
    """Kandidat tanpa jembatan > 10 m bila ada; selain itu kandidat lewat jembatan (cadangan)."""
    tanpa = idx_k[biaya_tes[idx_k, n] < BIAYA_CADANGAN_JEMBATAN]
    return tanpa if len(tanpa) else idx_k


kelompok_porsi, lp_pasangan = {}, []   # n -> (kelompok, kandidat_utama); pasangan LP (n, k)
for n in merah_idx:
    fin = np.flatnonzero(np.isfinite(biaya_tes[:, n]))
    if len(fin) == 0:
        continue
    sempat = fin[eta_tes[fin, n] <= BATAS_SEMPAT_MENIT]
    cap_s = pilih_tanpa_jembatan(sempat[berkap[sempat]], n) if berkap[sempat].any() else sempat[:0]
    if eta_keluar[n] <= BATAS_SEMPAT_MENIT:
        kelompok_porsi[n] = ("cadangan_keluar", cap_s)
    elif len(cap_s):
        kelompok_porsi[n] = ("beban", cap_s)
        lp_pasangan += [(n, k) for k in cap_s]
    elif len(sempat):
        kelompok_porsi[n] = ("tanpa_kapasitas", pilih_tanpa_jembatan(sempat, n))
    else:
        kelompok_porsi[n] = ("tidak_sempat", pilih_tanpa_jembatan(fin, n))

# Program linear untuk kelompok "beban". Variabel: x[n,k] (jiwa) + kelebihan[n]. Simpang tanpa penduduk diberi
# permintaan 0,001 jiwa supaya tetap mendapat porsi yang deterministik.
lp_n = np.array([p[0] for p in lp_pasangan], dtype=int)
lp_k = np.array([p[1] for p in lp_pasangan], dtype=int)
simpang_beban = np.unique(lp_n)
baris_simpang = {n: i for i, n in enumerate(simpang_beban)}
perlu = np.maximum(demand[simpang_beban], 1e-3)
nv, ns = len(lp_pasangan), len(simpang_beban)
BIAYA_KELEBIHAN = 1e4
c_lp = np.concatenate([eta_tes[lp_k, lp_n] + 1e-6 * lp_k, np.full(ns, BIAYA_KELEBIHAN)])
A_eq = coo_matrix((np.ones(nv + ns), (np.concatenate([[baris_simpang[n] for n in lp_n], np.arange(ns)]),
                                      np.arange(nv + ns))), shape=(ns, nv + ns))
tes_lp = np.unique(lp_k)
baris_tes = {k: i for i, k in enumerate(tes_lp)}
A_ub = coo_matrix((np.ones(nv), ([baris_tes[k] for k in lp_k], np.arange(nv))), shape=(len(tes_lp), nv + ns))
lp = linprog(c_lp, A_ub=A_ub.tocsr(), b_ub=kap_tes_rec[tes_lp], A_eq=A_eq.tocsr(), b_eq=perlu,
             bounds=(0, None), method="highs")
assert lp.status == 0, lp.message
x_lp, kelebihan = lp.x[:nv], lp.x[nv:]
beban_tes = np.bincount(lp_k, weights=x_lp, minlength=len(tes))
alok = {}
for (n, k), v in zip(lp_pasangan, x_lp):
    if v > 1e-9:
        alok.setdefault(n, {})[k] = alok.get(n, {}).get(k, 0.0) + v
for i, n in enumerate(simpang_beban):
    if kelebihan[i] > 1e-9:  # tidak tertampung -> TES sempat tercepat (dicatat sebagai kelebihan kapasitas)
        k = min(kelompok_porsi[n][1], key=lambda k: (eta_tes[k, n], k))
        alok.setdefault(n, {})[k] = alok.get(n, {}).get(k, 0.0) + kelebihan[i]
        beban_tes[k] += kelebihan[i]
sisa_kap = np.where(berkap, np.maximum(np.nan_to_num(kap_tes_rec) - beban_tes, 0.0), 0.0)

share_rows, porsi_ringkas = [], Counter()
for n, (kel, utama) in kelompok_porsi.items():
    porsi = {}
    if kel == "beban":
        tot = sum(alok[n].values())
        porsi = {k: v / tot for k, v in alok[n].items()}
    elif kel == "cadangan_keluar" and len(utama):
        bobot = sisa_kap[utama] if sisa_kap[utama].sum() > 0 else kap_tes_rec[utama]
        porsi = {k: b / bobot.sum() for k, b in zip(utama, bobot) if b > 0}
    else:
        if kel == "cadangan_keluar":   # keluar zona sempat, tetapi tidak ada TES berkapasitas yang sempat
            fin = np.flatnonzero(np.isfinite(biaya_tes[:, n]))
            sempat = fin[eta_tes[fin, n] <= BATAS_SEMPAT_MENIT]
            utama = pilih_tanpa_jembatan(sempat if len(sempat) else fin, n)
        porsi = {min(utama, key=lambda k: (eta_tes[k, n], k)): 1.0}
    porsi_ringkas[kel] += 1
    # Baris: berporsi dulu, lalu cadangan yang sempat (berkapasitas dulu), lalu (bila tak ada yang sempat) yang tercepat.
    fin = np.flatnonzero(np.isfinite(biaya_tes[:, n]))
    sempat = fin[eta_tes[fin, n] <= BATAS_SEMPAT_MENIT]
    lain = [k for k in sorted(sempat, key=lambda k: (not berkap[k], biaya_tes[k, n] >= BIAYA_CADANGAN_JEMBATAN, eta_tes[k, n], k))
            if k not in porsi]
    if not len(sempat):
        lain = [k for k in sorted(fin, key=lambda k: (biaya_tes[k, n] >= BIAYA_CADANGAN_JEMBATAN, eta_tes[k, n], k)) if k not in porsi][:2]
    urut = sorted(porsi, key=lambda k: (-porsi[k], eta_tes[k, n], k)) + lain
    for u, k in enumerate(urut[:max(MAKS_BARIS_PORSI, len(porsi))], start=1):
        share_rows.append((int(node_ids[n]), u, "TES", tes.at[k, "facility_id"], float(round(porsi.get(k, 0.0), 6)),
                           int(eta_tes[k, n] <= BATAS_SEMPAT_MENIT), round(float(eta_tabel(eta_tes[k, n])), 2),
                           "tb_tes_next", int(berkap[k]), int(kel == "cadangan_keluar"), k, n))
# Pembulatan 6 desimal: geser selisihnya ke baris porsi terbesar agar jumlah per simpang tepat 1.
_df_sr = pd.DataFrame(share_rows, columns=["o", "u", "j", "f", "p", "s", "e", "sj", "kc", "cd", "k", "n"])
_selisih = 1.0 - _df_sr.groupby("o")["p"].transform("sum")
_df_sr.loc[_df_sr["u"] == 1, "p"] = (_df_sr["p"] + _selisih)[_df_sr["u"] == 1].round(6)
# Susun ulang urutan setelah pembulatan (porsi seri bisa bertukar): berporsi menurut porsi, waktu, TES;
# baris berporsi 0 tetap dengan urutan cadangannya.
_df_sr["_nol"] = _df_sr["p"] <= 0
_df_sr["_kunci"] = np.where(_df_sr["_nol"], _df_sr["u"], 0)
_df_sr = _df_sr.sort_values(["o", "_nol", "_kunci", "p", "e", "f"], ascending=[True, True, True, False, True, True])
_df_sr["u"] = _df_sr.groupby("o").cumcount() + 1
_df_sr = _df_sr.drop(columns=["_nol", "_kunci"])
share_rows = list(_df_sr.itertuples(index=False, name=None))

# tb_tes_next: rantai simpul untuk setiap (simpang, TES) di tb_route_shares, satu pohon per TES.
tes_next_rows = []
for k, grp in _df_sr.groupby("k"):
    nh = pred_tes[inv_tes[k]]
    asal = np.zeros(N, dtype=bool)
    asal[grp["n"].to_numpy()] = True
    tanda = tandai_rantai(nh, asal)
    for n in np.flatnonzero(tanda & (nh >= 0)):
        tes_next_rows.append((tes.at[k, "facility_id"], int(node_ids[n]), int(node_ids[nh[n]])))
share_rows = [r[:10] for r in share_rows]

# Ringkasan model (pada t = 0, dari simpang, BATAS_SEMPAT_MENIT).
jiwa_beban = demand[simpang_beban].sum()
jiwa_kelebihan = kelebihan.sum()
beban_rasio = np.where(berkap, beban_tes / np.where(berkap, kap_tes_rec, 1.0), np.nan)
tes_lebih = int(np.sum(berkap & (beban_tes > np.nan_to_num(kap_tes_rec) + 0.5)))  # > 0,5 jiwa di atas kapasitas
jiwa_kel = {kel: demand[[n for n, (g, _) in kelompok_porsi.items() if g == kel]].sum() for kel in porsi_ringkas}
tujuan_sempat = np.zeros(N, dtype=bool)
tujuan_sempat[merah_idx] = eta_keluar[merah_idx] <= BATAS_SEMPAT_MENIT
for n, (kel, _) in kelompok_porsi.items():
    if kel in ("beban", "tanpa_kapasitas"):
        tujuan_sempat[n] = True
beban_tes_df = pd.DataFrame({"tes_id": tes["facility_id"], "nama": tes["Nama_Fasum"], "kelurahan": tes["KEL"].map(judul),
                             "kapasitas": kap_tes_rec, "beban_model_jiwa": beban_tes.round(1),
                             "rasio_beban": np.round(beban_rasio, 3),
                             "simpang_berporsi": [int(((_df_sr["k"] == k) & (_df_sr["p"] > 0) & (_df_sr["cd"] == 0)).sum())
                                                  for k in range(len(tes))]})

# ==============================================================================
# 8. POLIGON ZONA MERAH & ZONA AMAN (DARI RASTER BAHAYA TSUNAMI)
# ==============================================================================
langkah("[8/9] Membentuk poligon zona merah dan zona aman...")
# Pita pantai di luar batas kelurahan dibagi ke kelurahan terdekat (diagram Voronoi titik batas kelurahan).
luar_kota = zona_merah.difference(kota)
_dekat = shapely.box(*luar_kota.buffer(500).bounds)
_titik, _label = [], []
for kel, geom in zip(gdf_kel["KEL"], gdf_kel.geometry):
    xy = shapely.get_coordinates(shapely.segmentize(geom.boundary, 20).intersection(_dekat))
    _titik.append(xy)
    _label += [kel] * len(xy)
_titik = np.vstack(_titik)
_titik, _unik = np.unique(np.round(_titik, 3), axis=0, return_index=True)
_label = np.array(_label)[_unik]
_sel = shapely.get_parts(shapely.voronoi_polygons(shapely.multipoints(_titik), extend_to=_dekat))
_pasangan = shapely.STRtree(shapely.points(_titik)).query(_sel, predicate="contains")
_pemilik = np.empty(len(_sel), dtype=object)
_pemilik[_pasangan[0]] = _label[_pasangan[1]]
wilayah_luar = {k: shapely.union_all(_sel[_pemilik == k]).intersection(luar_kota) for k in set(_pemilik) - {None}}
inundation_rows, safe_zone_rows = [], []
for kel, geom in zip(gdf_kel["KEL"], gdf_kel.geometry):
    merah = geom.intersection(zona_merah)
    if kel in wilayah_luar:
        merah = merah.union(wilayah_luar[kel])
    hijau = geom.intersection(daratan).difference(zona_merah)
    # Serpihan < 100 m2 di sepanjang pantai hanyalah sisa pembulatan geometri, bukan zona hijau.
    hijau = shapely.union_all([p for p in shapely.get_parts(hijau) if p.area >= 100])
    if not merah.is_empty and merah.area > 100:
        inundation_rows.append((judul(kel), "Tinggi", wkt_multipolygon(gpd.GeoSeries([merah], crs=CRS_METER).to_crs("EPSG:4326").iloc[0])))
    if not hijau.is_empty and hijau.area > 100:
        safe_zone_rows.append((judul(kel), None, wkt_multipolygon(gpd.GeoSeries([hijau], crs=CRS_METER).to_crs("EPSG:4326").iloc[0])))
print(f"      Zona merah: {len(inundation_rows)} poligon kelurahan | zona aman: {len(safe_zone_rows)} | "
      f"pita pantai luar batas kelurahan dibagi ke {len(wilayah_luar)} kelurahan")

# ==============================================================================
# 9. TULIS SQLITE
# ==============================================================================
langkah(f"[9/9] Menulis {DB_PATH}...")
os.makedirs(DIR_HASIL, exist_ok=True)
if os.path.exists(DB_PATH):
    os.remove(DB_PATH)
conn = sqlite3.connect(DB_PATH)
cur = conn.cursor()

# --- Tabel inti (kontrak DB aplikasi, siagapadang docs/PEMBAGIAN_TUGAS_BPBD.md §2.1) ---
# Kolom baru sesuai kontrak: tb_nodes.jarak_pantai_m (perlu penyesuaian NodeEntity di aplikasi),
# tb_tes.sumber/jarak_pantai_m/lantai, tb_tea.jarak_pantai_m, v_fasilitas_evakuasi.sumber, tb_bridge_edges.
cur.execute("CREATE TABLE tb_nodes (node_id INTEGER PRIMARY KEY, lat REAL, lon REAL, is_safe INTEGER DEFAULT 0, "
            "jarak_pantai_m INTEGER)")
cur.executemany("INSERT INTO tb_nodes VALUES (?, ?, ?, ?, ?)",
                [(int(node_ids[i]), float(lat[i]), float(lon[i]), int(is_safe[i]), int(round(float(d_pantai[i]))))
                 for i in range(N)])
cur.execute("CREATE INDEX idx_tb_nodes_lat_lon ON tb_nodes(lat, lon)")

# kapasitas: daya tampung dari data BPBD (2025 / daftar resmi 2019 / verifikasi 2019), KOSONG bila tidak ada.
cur.execute("CREATE TABLE tb_tes (tes_id TEXT PRIMARY KEY, nama_tes TEXT, zona TEXT, kapasitas REAL, lat REAL, lon REAL, "
            "sumber TEXT, jarak_pantai_m INTEGER, lantai INTEGER, nearest_node_id INTEGER, snap_dist_m REAL)")
# nearest_node_id = ujung rantai tb_tes_next; snap_dist_m = jalan lurus simpul -> titik TES (sudah di eta_tabel).
cur.executemany("INSERT INTO tb_tes VALUES (?, ?, ?, ?, ?, ?, ?, ?, ?, ?, ?)",
                [(r.facility_id, r.Nama_Fasum, judul(r.KEL), None if pd.isna(r.kapasitas_data) else float(r.kapasitas_data),
                  float(r.lat), float(r.lon), r.sumber, int(round(r.d_pantai_m)), None if pd.isna(r.lantai) else int(r.lantai),
                  int(node_ids[r.node_idx]), round(float(r.snap_dist_m), 1))
                 for r in tes.itertuples()])

cur.execute("CREATE TABLE tb_routes (origin_node_id INTEGER PRIMARY KEY, rank_1_tes TEXT, rank_1_path TEXT, rank_1_eta REAL, "
            "rank_2_tes TEXT, rank_2_path TEXT, rank_2_eta REAL, rank_3_tes TEXT, rank_3_path TEXT, rank_3_eta REAL)")
cur.executemany("INSERT INTO tb_routes VALUES (?, ?, ?, ?, ?, ?, ?, ?, ?, ?)", route_rows)

cur.execute("CREATE TABLE tb_edges (edge_id INTEGER PRIMARY KEY AUTOINCREMENT, u INTEGER, v INTEGER, length REAL, geometry TEXT)")
cur.executemany("INSERT INTO tb_edges (u, v, length, geometry) VALUES (?, ?, ?, ?)", edge_rows)

cur.execute("CREATE TABLE tb_inundation_zones (zone_id INTEGER PRIMARY KEY AUTOINCREMENT, nama_zona TEXT, tingkat_bahaya TEXT, geometry_wkt TEXT)")
cur.executemany("INSERT INTO tb_inundation_zones (nama_zona, tingkat_bahaya, geometry_wkt) VALUES (?, ?, ?)", inundation_rows)
cur.execute("CREATE TABLE tb_safe_zones (safe_zone_id INTEGER PRIMARY KEY AUTOINCREMENT, nama_zona TEXT, elevasi_m REAL, geometry_wkt TEXT)")
cur.executemany("INSERT INTO tb_safe_zones (nama_zona, elevasi_m, geometry_wkt) VALUES (?, ?, ?)", safe_zone_rows)

cur.execute("""CREATE TABLE tb_tea (
    tea_id TEXT PRIMARY KEY,
    kode_tea TEXT NOT NULL,
    sektor TEXT NOT NULL,
    nama_tea TEXT NOT NULL,
    kelurahan TEXT,
    kecamatan TEXT,
    tipe_fasilitas TEXT,
    kapasitas REAL NOT NULL,
    lat REAL NOT NULL,
    lon REAL NOT NULL,
    nearest_node_id INTEGER,
    rute_evakuasi TEXT,
    jarak_pantai_m INTEGER,
    sumber TEXT,
    snap_dist_m REAL
)""")
# snap_dist_m: jalan lurus nearest_node_id -> titik TEA; tambahkan ke waktu rantai tb_tea_next.
cur.executemany("INSERT INTO tb_tea VALUES (?, ?, ?, ?, ?, ?, ?, ?, ?, ?, ?, ?, ?, ?, ?)",
                [(r.facility_id, r.facility_id.replace("_", " "), judul(r.KEC), r.Nama_Fasum, judul(r.KEL),
                  judul(r.KEC), "TEA", float(r.kapasitas), float(r.lat), float(r.lon),
                  int(node_ids[r.node_idx]), None, int(round(r.d_pantai_m)), r.sumber, round(float(r.snap_dist_m), 1))
                 for r in tea.itertuples()])
cur.execute("CREATE INDEX idx_tea_sektor ON tb_tea(sektor)")

cur.execute("CREATE TABLE tb_tea_routes (origin_node_id INTEGER PRIMARY KEY, nearest_tea_id TEXT, alt_tea_id TEXT)")
cur.executemany("INSERT INTO tb_tea_routes VALUES (?, ?, ?)", tea_route_rows)
cur.execute("CREATE INDEX idx_tea_routes_tea_id ON tb_tea_routes(nearest_tea_id)")

cur.execute("""CREATE TABLE tb_tea_next (
    tea_id       TEXT    NOT NULL,
    node_id      INTEGER NOT NULL,
    next_node_id INTEGER NOT NULL,
    PRIMARY KEY (tea_id, node_id)
) WITHOUT ROWID""")
cur.executemany("INSERT INTO tb_tea_next VALUES (?, ?, ?)", tea_next_rows)

# safe_zone_id merujuk ke tb_safe_zones (zona hijau kelurahan tempat node tujuan berada). Kolom ini
# dipakai aplikasi sejak dataset 2026.09.28 (JOIN ke tb_safe_zones untuk nama zona).
id_zona_aman = {nama: i + 1 for i, (nama, _, _) in enumerate(safe_zone_rows)}


def id_zona_node(node_id):
    return id_zona_aman.get(judul(kel_node[idx_of[str(node_id)]]))


cur.execute("CREATE TABLE tb_safe_routes (origin_node_id INTEGER PRIMARY KEY, safe_node_id INTEGER, safe_zone_nama TEXT, "
            "safe_eta REAL, safe_zone_id INTEGER)")
cur.executemany("INSERT INTO tb_safe_routes VALUES (?, ?, ?, ?, ?)", [r + (id_zona_node(r[1]),) for r in safe_route_rows])
cur.execute("CREATE TABLE tb_safe_next (node_id INTEGER, next_node_id INTEGER, PRIMARY KEY (node_id, next_node_id))")
cur.executemany("INSERT INTO tb_safe_next VALUES (?, ?)", safe_next_rows)

# Porsi tujuan TES (docs/kontrak_porsi_tujuan.md). Jumlah porsi per origin_node_id = 1; porsi 0 = kandidat cadangan.
cur.execute("""CREATE TABLE tb_route_shares (
    origin_node_id     INTEGER NOT NULL,
    urutan             INTEGER NOT NULL,
    jenis              TEXT    NOT NULL,
    facility_id        TEXT    NOT NULL,
    porsi              REAL    NOT NULL,
    sempat_15          INTEGER NOT NULL,
    eta_tabel          REAL    NOT NULL,
    sumber_jalur       TEXT    NOT NULL,
    kapasitas_tercatat INTEGER NOT NULL,
    cadangan           INTEGER NOT NULL,
    PRIMARY KEY (origin_node_id, urutan),
    UNIQUE (origin_node_id, facility_id)
) WITHOUT ROWID""")
cur.executemany("INSERT INTO tb_route_shares VALUES (?, ?, ?, ?, ?, ?, ?, ?, ?, ?)", share_rows)
cur.execute("""CREATE TABLE tb_tes_next (
    tes_id       TEXT    NOT NULL,
    node_id      INTEGER NOT NULL,
    next_node_id INTEGER NOT NULL,
    PRIMARY KEY (tes_id, node_id)
) WITHOUT ROWID""")
cur.executemany("INSERT INTO tb_tes_next VALUES (?, ?, ?)", tes_next_rows)

cur.execute("""CREATE VIEW v_fasilitas_evakuasi AS
SELECT tes_id AS facility_id, tes_id AS kode, nama_tes AS nama, 'TES' AS jenis, 'Vertikal' AS tipe_evakuasi,
       zona AS zona_sektor, kapasitas, lat, lon, sumber FROM tb_tes
UNION ALL
SELECT tea_id AS facility_id, kode_tea AS kode, nama_tea AS nama, 'TEA' AS jenis, 'Horizontal' AS tipe_evakuasi,
       sektor AS zona_sektor, kapasitas, lat, lon, sumber FROM tb_tea""")

# Ruas tb_edges yang memuat jembatan > 10 m (kontrak H-4); aplikasi memberi keterangan "lewat jembatan".
cur.execute("CREATE TABLE tb_bridge_edges (edge_id INTEGER PRIMARY KEY)")
cur.executemany("INSERT INTO tb_bridge_edges VALUES (?)", [(int(j) + 1,) for j in np.flatnonzero(jembatan_besar_baris)])

# --- Tabel tambahan V4 ---
# Rute zona aman per node zona merah ke titik zona hijau terjauh dari pantai yang sempat <= 20 menit (lolos syarat
# arah). kelompok = nomor titik tujuan (kunci rantai);
# aplikasi menelusuri tb_safe_next_v2 dengan kelompok milik node asal sampai node tanpa next hop.
cur.execute("""CREATE TABLE tb_safe_routes_v2 (
    origin_node_id INTEGER PRIMARY KEY, kelompok INTEGER NOT NULL, safe_node_id INTEGER NOT NULL,
    safe_zone_nama TEXT, safe_eta REAL, safe_d_pantai_m REAL, mendekat_pantai_maks_m REAL, safe_zone_id INTEGER)""")
cur.executemany("INSERT INTO tb_safe_routes_v2 VALUES (?, ?, ?, ?, ?, ?, ?, ?)",
                [r + (id_zona_node(r[2]),) for r in safe2_route_rows])
cur.execute("""CREATE TABLE tb_safe_next_v2 (
    kelompok     INTEGER NOT NULL,
    node_id      INTEGER NOT NULL,
    next_node_id INTEGER NOT NULL,
    PRIMARY KEY (kelompok, node_id)
) WITHOUT ROWID""")
cur.executemany("INSERT INTO tb_safe_next_v2 VALUES (?, ?, ?)", safe2_next_rows)

cur.execute("""CREATE TABLE tb_fasilitas_info (
    facility_id TEXT PRIMARY KEY, jenis TEXT, nama TEXT, kelurahan TEXT, kecamatan TEXT,
    dipakai INTEGER, alasan_tidak_dipakai TEXT, kapasitas REAL, kapasitas_sumber TEXT,
    d_pantai_m REAL, indeks_bahaya REAL, jumlah_lantai_2019 INTEGER, status_bpbd_2019 TEXT, nama_bpbd_2019 TEXT,
    kapasitas_2019 REAL, luas_jejak_bangunan_m2 REAL,
    nearest_node_id INTEGER, snap_dist_m REAL, lat REAL, lon REAL, nama_bpbd TEXT,
    sumber TEXT, nama_daftar_resmi_bpbd TEXT, lantai INTEGER, koordinat_sumber TEXT)""")
cur.executemany("INSERT INTO tb_fasilitas_info VALUES (?, ?, ?, ?, ?, ?, ?, ?, ?, ?, ?, ?, ?, ?, ?, ?, ?, ?, ?, ?, ?, ?, ?, ?, ?)",
                [(r.facility_id, r.Jns_fasili, r.Nama_Fasum, judul(r.KEL), judul(r.KEC), int(r.dipakai),
                  r.alasan_tidak_dipakai or None, float(r.kapasitas), r.kapasitas_sumber, round(float(r.d_pantai_m), 1),
                  None if np.isnan(r.indeks_bahaya) else round(float(r.indeks_bahaya), 4),
                  None if pd.isna(r.lantai_2019) else int(r.lantai_2019), r.status_2019, r.nama_2019,
                  None if pd.isna(r.kapasitas_2019) else float(r.kapasitas_2019),
                  None if pd.isna(r.luas_jejak_m2) else round(float(r.luas_jejak_m2), 1),
                  int(node_ids[r.node_idx]), round(float(r.snap_dist_m), 1), float(r.lat), float(r.lon), r.nama_bpbd,
                  r.sumber, r.nama_bpbd_ok, None if pd.isna(r.lantai) else int(r.lantai), r.koordinat_sumber)
                 for r in fas.itertuples()])

cur.execute("""CREATE TABLE tb_node_info (
    node_id INTEGER PRIMARY KEY, kelurahan TEXT, d_pantai_m REAL, indeks_bahaya REAL, demand_jiwa REAL,
    rute_tes_lewat_jembatan INTEGER, rute_aman_lewat_jembatan INTEGER,
    kantong_aman INTEGER, rute_tes_mendekat_pantai_m REAL, rute_aman_mendekat_pantai_m REAL)""")
jemb_aman_node = np.where(is_safe == 0, jemb_aman2, jemb_aman.astype(bool))
cur.executemany("INSERT INTO tb_node_info VALUES (?, ?, ?, ?, ?, ?, ?, ?, ?, ?)",
                [(int(node_ids[i]), judul(kel_node[i]) or None, round(float(d_pantai[i]), 1),
                  None if np.isnan(indeks_bahaya_node[i]) else round(float(indeks_bahaya_node[i]), 4),
                  round(float(demand[i]), 3), int(rank1_jembatan[i]), int(jemb_aman_node[i]), int(kantong_aman_i),
                  round(float(rank1_mendekat[i]), 1) if rank1_tes[i] >= 0 else None,
                  None if np.isnan(mendekat_aman2[i]) else round(float(mendekat_aman2[i]), 1))
                 for i, kantong_aman_i in zip(range(N), kantong_node)])

cur.execute("CREATE TABLE tb_jalur_resmi (u INTEGER, v INTEGER, PRIMARY KEY (u, v))")
cur.executemany("INSERT INTO tb_jalur_resmi VALUES (?, ?)",
                [(int(node_ids[a]), int(node_ids[b])) for (a, b) in kunci_arr[jalur_resmi]])

# Profil tsunami per kelurahan dari tabel KRB 2023-2027 (kolom sesuai urutan tabel BPBD).
kolom_krb = {3: "luas_bahaya_rendah_ha", 4: "luas_bahaya_sedang_ha", 5: "luas_bahaya_tinggi_ha", 6: "luas_bahaya_total_ha",
             7: "kelas_bahaya", 8: "jiwa_terpapar", 9: "jiwa_umur_rentan", 10: "jiwa_miskin", 11: "jiwa_disabilitas",
             12: "kelas_penduduk_terpapar", 15: "kerugian_total_juta_rp", 19: "kelas_kerentanan",
             22: "indeks_kesiapsiagaan", 23: "kelas_kesiapsiagaan", 24: "indeks_kapasitas", 25: "kelas_kapasitas",
             30: "indeks_risiko", 31: "kelas_risiko"}
tb_kel = krb[[1, 2] + list(kolom_krb)].rename(columns={1: "kecamatan", 2: "kelurahan", **kolom_krb})
tb_kel["kecamatan"] = tb_kel["kecamatan"].astype(str).map(judul)
tb_kel["node_zona_merah"] = [int(((kel_node == k) & (is_safe == 0)).sum()) for k in krb["KEL"]]
# Sisa pelanggaran yang tak terhindarkan: jiwa yang rute zona aman v2-nya sempat mendekati pantai
# lebih dari toleransi (jalan memang hanya ke arah itu) -> usulan lokasi TES/jalur baru ke BPBD.
mendekat_berarti = (is_safe == 0) & (np.nan_to_num(mendekat_aman2) > TOLERANSI_MENDEKAT_PANTAI_M)
tanpa_rute_aman = (is_safe == 0) & np.isnan(eta_aman2)
tb_kel["jiwa_rute_aman_mendekat_pantai"] = [round(float(demand[(kel_node == k) & mendekat_berarti].sum()), 1) for k in krb["KEL"]]
tb_kel["jiwa_tanpa_rute_aman"] = [round(float(demand[(kel_node == k) & tanpa_rute_aman].sum()), 1) for k in krb["KEL"]]
tb_kel["jiwa_tambahan_peta_evakuasi"] = [round(float(jiwa_tambahan.get(k, 0.0)), 1) for k in krb["KEL"]]
tb_kel.to_sql("tb_kelurahan_info", conn, index=False)

versi = ARGS.versi or datetime.now().strftime("%Y.%m.%d")
if not re.fullmatch(r"\d+(?:\.\d+)*", versi):
    sys.exit(f"[ERROR] Versi harus angka bertingkat (mis. 2026.10.12), bukan {versi!r}")
metadata = {
    "versi": versi,
    "sumber_tes_tea": "2_TES_TEA_Padang.shp (digitasi staf GIS BPBD atas kesepakatan Kelurahan Tangguh / latihan 2025)",
    "sumber_label_bpbd": "TES yang cocok dengan Daftar Shelter OK.xlsx sheet 'TES OK' (3 shelter + 59 bangunan potensial "
                         "Bidang RR 2019) diberi sumber BPBD; selebihnya WARGA (lapis 'Kesepakatan warga')",
    "sumber_garis_pantai": SUMBER_PANTAI,
    "sumber_jembatan": SUMBER_JEMBATAN,
    "sumber_zona_merah": SUMBER_ZONA,
    "catatan_penduduk": "demand_jiwa = jiwa terpapar KRB per kelurahan (disebar ke bangunan di landaan KRB) ditambah "
                        "perkiraan penduduk bangunan di zona merah tambahan peta evakuasi (kepadatan per luas bangunan "
                        "kelurahan yang sama; median kota bila kelurahan itu tidak punya landaan KRB)",
    "sumber_penduduk": "BPBD - KRB Kota Padang 2023-2027, penduduk terpapar tsunami per kelurahan",
    "sumber_verifikasi_gedung": "BPBD - Daftar Shelter OK.xlsx (verifikasi 2019: lantai & kapasitas)",
    "sumber_jalur_resmi": "BPBD - Jalur_evakuasi_Padang.shp (jalur per RT/RW Kelurahan Tangguh)",
    "sumber_jaringan_jalan": "OpenStreetMap, graf pejalan kaki OSMnx (network_type walk) Kota Padang: "
                             + G.graph.get("sumber_data", "graph_from_place lewat Overpass, 8 Agustus 2026"),
    "sumber_sebaran_penduduk": "BPBD - Basemap.gdb Bangunan_AR (jejak bangunan RTRW di zona merah)",
    "jalur_resmi_faktor": str(JALUR_RESMI_FAKTOR),
    "m2_per_orang_estimasi_kapasitas": str(M2_PER_ORANG),
    "kecepatan_jalan_ms": str(KECEPATAN_JALAN_MS),
    "kecepatan_kolom_eta_ms": str(KECEPATAN_TABEL_MS),
    "catatan_eta": "rank_k_eta dan safe_eta disimpan pada 1,2 m/s (kontrak §2.1); waktu riil pada 0,894 m/s = eta x 1,2 / 0,894. "
                   "Batas 20 menit riil setara eta tabel <= 14,9 menit; batas sempat 15 menit riil setara eta tabel <= 11,175 menit.",
    "arah_min_sin": f"{ARAH_MIN_SIN:.4f}",
    "arah_jarak_dekat_m": str(ARAH_JARAK_DEKAT_M),
    "jembatan_min_m": str(JEMBATAN_MIN_M),
    "batas_waktu_menit": str(BATAS_WAKTU_MENIT),
    "batas_sempat_menit": str(BATAS_SEMPAT_MENIT),
    "toleransi_mendekat_pantai_m": str(TOLERANSI_MENDEKAT_PANTAI_M),
    "penalti_mendekat_pantai": str(PENALTI_MENDEKAT_PANTAI),
    "bobot_per_meter_mendekat_pantai": str(BOBOT_PER_METER_MENDEKAT_PANTAI),
    "penalti_jembatan": str(PENALTI_JEMBATAN),
    "gabung_jarak_m": str(GABUNG_JARAK_M),
    "luas_min_zona_aman_ha": str(LUAS_MIN_ZONA_AMAN_HA),
    "aturan_tujuan": "K-B6 (12 Oktober): bila TEA atau zona hijau sempat <= 15 menit riil (eta tabel <= 11,175), yang "
                     "terjauh dari pantai dipilih; bila tidak, TES dari porsi tb_route_shares di antara yang sempat; bila tidak "
                     "ada yang sempat, yang tercepat. "
                     "tb_safe_routes_v2 = titik zona hijau terjauh dari pantai yang sempat <= 15 menit, atau batas zona hijau "
                     "termurah. Urutan rank_1..3 TES dan nearest/alt TEA = terjauh dari pantai di antara yang <= 20 menit "
                     f"(eta tabel <= 14,9), lalu tercepat. Semua tujuan lolos syarat arah; rute tanpa jembatan > {JEMBATAN_MIN_M:g} m didahulukan.",
    "skenario_porsi": f"Porsi TES hanya ke {int(berkap.sum())} TES berkapasitas tercatat (data BPBD); "
                      f"{int((~berkap).sum())} TES tanpa kapasitas hanya cadangan (kapasitas_tercatat = 0) bagi simpang tanpa "
                      "TES berkapasitas, TEA, atau zona hijau yang sempat <= 15 menit. Kapasitas tidak diestimasi.",
    "metode_porsi": "Program linear serentak untuk semua simpang zona merah yang pada t = 0 tidak punya TEA/zona hijau "
                    "sempat <= 15 menit: minimum total jiwa x menit tempuh riil (0,894 m/s, dari simpang, termasuk jalan "
                    "lurus ke titik TES), beban tiap TES <= kapasitas, kandidat = TES berkapasitas yang lolos arah dan sempat "
                    f"(tanpa jembatan > {JEMBATAN_MIN_M:g} m bila ada). Kelebihan -> TES sempat tercepat (dicatat). Deterministik, tanpa "
                    "bilangan acak; seri dipecah 1e-6 menit per nomor TES. Simpang yang keluar zona diberi porsi cadangan "
                    "(cadangan = 1) sebanding sisa kapasitas. Penduduk: tb_node_info.demand_jiwa (simpang tanpa penduduk "
                    "dihitung 0,001 jiwa). Solver: scipy.optimize.linprog (HiGHS).",
    "sumber_kapasitas_tes": "Kolom Kapasitas 2_TES_TEA_Padang.shp (BPBD 2025: perkiraan kesepakatan warga Kelurahan "
                            "Tangguh, tanpa standar luas per orang), lalu daftar resmi dan verifikasi BPBD 2019.",
    "catatan_rute_aman": "Navigasi zona aman: tb_safe_routes_v2 + tb_safe_next_v2 (kelompok milik node asal), tujuan = titik "
                         "zona hijau terjauh dari pantai yang sempat <= 15 menit. tb_safe_routes (pohon global ke batas "
                         "zona hijau terdekat, safe_eta = 0 di zona hijau) untuk status tiba dan kompatibilitas; baris "
                         "zona merahnya hanya yang lolos syarat arah.",
    "catatan_tingkat_bahaya": "tb_inundation_zones.tingkat_bahaya bernilai 'Tinggi' untuk seluruh zona merah (peta evakuasi hanya merah/hijau)",
}
cur.execute("CREATE TABLE tb_metadata (kunci TEXT PRIMARY KEY, nilai TEXT)")
cur.executemany("INSERT INTO tb_metadata VALUES (?, ?)", list(metadata.items()))

conn.commit()
cur.execute("VACUUM")
conn.close()

sha = hashlib.sha256(open(DB_PATH, "rb").read()).hexdigest()
ukuran = os.path.getsize(DB_PATH)

# Zip dengan tanggal tetap supaya checksum zip ikut deterministik.
info = zipfile.ZipInfo(os.path.basename(DB_PATH), date_time=(1980, 1, 1, 0, 0, 0))
info.compress_type = zipfile.ZIP_DEFLATED
with zipfile.ZipFile(ZIP_PATH, "w") as zf:
    with open(DB_PATH, "rb") as f:
        zf.writestr(info, f.read(), compresslevel=9)
sha_zip = hashlib.sha256(open(ZIP_PATH, "rb").read()).hexdigest()
with open(MANIFEST_PATH, "w", encoding="utf-8") as f:
    json.dump({
        "version": versi,
        "filename": os.path.basename(ZIP_PATH),
        "size_bytes": os.path.getsize(ZIP_PATH),
        "checksum_sha256": sha_zip.upper(),
        "db_filename": os.path.basename(DB_PATH),
        "db_size_bytes": ukuran,
        "db_checksum_sha256": sha.upper(),
        "description": "Siaga Padang V4 Database (data BPBD KRB 2023-2027, TES/TEA 2025, aturan evakuasi BPBD)",
    }, f, indent=2)
    f.write("\n")
with open(MANIFEST_ANDROID_PATH, "w", encoding="utf-8") as f:
    json.dump({"version": versi, "checksum": sha, "size_bytes": ukuran}, f, indent=2)
    f.write("\n")

# ==============================================================================
# KELUARAN PENDUKUNG: DAFTAR TES/TEA (H-1) & PETA CELAH (H-7)
# ==============================================================================
total_jiwa = demand.sum()
merah = is_safe == 0
# Daftar TES/TEA bersih: nama unik, koordinat, sumber, daya tampung, lantai.
kol_csv = ["facility_id", "Jns_fasili", "Nama_Fasum", "nama_bpbd", "sumber", "dipakai", "alasan_tidak_dipakai", "KEL", "KEC",
           "lat", "lon", "kapasitas_data", "kapasitas_sumber", "lantai", "d_pantai_m", "nama_bpbd_ok", "koordinat_sumber"]
daftar = fas[kol_csv].rename(columns={"Jns_fasili": "jenis", "Nama_Fasum": "nama", "nama_bpbd": "nama_asli",
                                      "KEL": "kelurahan", "KEC": "kecamatan", "kapasitas_data": "kapasitas",
                                      "d_pantai_m": "jarak_pantai_m", "nama_bpbd_ok": "nama_daftar_resmi_bpbd"})
daftar["kelurahan"] = daftar["kelurahan"].map(judul)
daftar["kecamatan"] = daftar["kecamatan"].map(judul)
daftar["kapasitas_sumber"] = np.where(daftar["kapasitas"].notna(), daftar["kapasitas_sumber"], "")
daftar["jarak_pantai_m"] = daftar["jarak_pantai_m"].round().astype(int)
daftar["lantai"] = daftar["lantai"].astype("Int64")
daftar["lat"], daftar["lon"] = daftar["lat"].round(7), daftar["lon"].round(7)
daftar.to_csv(os.path.join(DIR_HASIL, "daftar_tes_tea.csv"), index=False, encoding="utf-8")
# Daftar resmi BPBD 2019 yang tidak punya titik di data 2025 (perlu koordinat dari BPBD).
cocok_ok = set(fas["nama_bpbd_ok"].dropna())
tanpa_titik = df_ok[~df_ok["nama_ok"].isin(cocok_ok)][["nama_ok", "alamat_ok", "status_ok", "lantai_ok", "kapasitas_ok"]]
tanpa_titik.columns = ["nama", "alamat", "status", "lantai", "kapasitas"]
tanpa_titik.to_csv(os.path.join(DIR_HASIL, "bpbd_2019_tanpa_titik.csv"), index=False, encoding="utf-8")

# Peta celah (H-7): waktu riil (0,894 m/s) ke tujuan tercepat yang lolos aturan, per node zona merah.
eta_min = np.full(N, INF)
for n, daftar_k in rank_tes.items():
    eta_min[n] = min(eta for _, eta in daftar_k)
ada_tea = np.flatnonzero(tea_r1 >= 0)
eta_min[ada_tea] = np.minimum(eta_min[ada_tea], eta_tea[tea_r1[ada_tea], ada_tea])
eta_min = np.fmin(eta_min, np.where(np.isnan(eta_aman2), INF, eta_aman2))
celah_rows = []
# Semua kelurahan yang punya simpul zona merah (termasuk yang zona merahnya hanya dari peta evakuasi).
for kel in list(krb["KEL"]) + sorted(set(kel_node[merah]) - set(krb["KEL"]) - {""}):
    m = merah & (kel_node == kel)
    if not m.any():
        continue
    celah_rows.append({"kelurahan": judul(kel), "kecamatan": judul(gdf_kel.loc[gdf_kel["KEL"] == kel, "KEC"].iloc[0])
                       if (gdf_kel["KEL"] == kel).any() else "",
                       "simpul_zona_merah": int(m.sum()),
                       "simpul_tidak_sempat_20_mnt": int((m & (eta_min > 20)).sum()),
                       "simpul_tidak_sempat_30_mnt": int((m & (eta_min > 30)).sum()),
                       "jiwa_terpapar": round(float(demand[m].sum())),
                       "jiwa_tidak_sempat_20_mnt": round(float(demand[m & (eta_min > 20)].sum())),
                       "jiwa_tidak_sempat_30_mnt": round(float(demand[m & (eta_min > 30)].sum()))})
celah = pd.DataFrame(celah_rows).sort_values("jiwa_tidak_sempat_20_mnt", ascending=False)
celah.to_csv(os.path.join(DIR_HASIL, "peta_celah_kelurahan.csv"), index=False, encoding="utf-8")
beban_tes_df.sort_values("rasio_beban", ascending=False).to_csv(os.path.join(DIR_HASIL, "beban_tes.csv"), index=False,
                                                                 encoding="utf-8")

# ==============================================================================
# LAPORAN
# ==============================================================================
tanpa_tes = merah & (rank1_tes < 0)
print("\n" + "=" * 80)
print("LAPORAN BUILD")
print("=" * 80)
print(f"Kecepatan jalan                  : {KECEPATAN_JALAN_MS} m/s ({KECEPATAN_JALAN_MS * 3.6:.2f} km/jam), batas {BATAS_WAKTU_MENIT:.0f} menit; "
      f"kolom ETA disimpan pada {KECEPATAN_TABEL_MS} m/s")
print(f"TES dipakai / TEA dipakai        : {len(tes)} / {len(tea)} | TES sumber BPBD: {(tes['sumber'] == 'BPBD').sum()}, "
      f"WARGA: {(tes['sumber'] == 'WARGA').sum()} | daftar resmi BPBD tanpa titik: {len(tanpa_titik)}")
print(f"TES tanpa daya tampung dari data BPBD (kolom kapasitas kosong): {tes['kapasitas_data'].isna().sum()}")
print(f"Node zona merah tanpa TES valid  : {tanpa_tes.sum():,} dari {merah.sum():,} (arahan: TEA / zona aman)")
print(f"Node zona merah tanpa tujuan apa pun yang lolos syarat arah: {(merah & ~np.isfinite(eta_min)).sum():,}")
for w in (20, 30):
    print(f"Tidak sempat {w} menit (0,894 m/s): {(merah & (eta_min > w)).sum() / merah.sum() * 100:.1f}% node zona merah, "
          f"{demand[merah & (eta_min > w)].sum():,.0f} jiwa ({demand[merah & (eta_min > w)].sum() / total_jiwa * 100:.1f}%)")
jiwa_merah = demand[merah].sum()
print(f"Porsi TES (t = 0, <= {BATAS_SEMPAT_MENIT:.0f} menit): " + ", ".join(
    f"{k} {v:,} simpang / {jiwa_kel[k]:,.0f} jiwa" for k, v in sorted(porsi_ringkas.items())))
print(f"  Beban model: {jiwa_beban:,.0f} jiwa ke {int((beban_tes >= 0.5).sum())} TES | kelebihan tak tertampung {jiwa_kelebihan:,.0f} jiwa | "
      f"TES melebihi kapasitas: {tes_lebih}")
print(f"  Jiwa dengan tujuan sempat <= {BATAS_SEMPAT_MENIT:.0f} menit: {demand[tujuan_sempat & merah].sum():,.0f} dari {jiwa_merah:,.0f} "
      f"({demand[tujuan_sempat & merah].sum() / jiwa_merah * 100:.1f}%; penyebut = jiwa di simpang zona merah) | "
      f"tb_route_shares {len(share_rows):,} baris, tb_tes_next {len(tes_next_rows):,} baris")
print(f"Rute cadangan lewat jembatan > {JEMBATAN_MIN_M:.0f} m: TES rank-1 {rank1_jembatan[merah].sum():,} node "
      f"({demand[rank1_jembatan & merah].sum():,.0f} jiwa) | zona aman v2 {jemb_aman2[merah].sum():,} node")
v2_ada = merah & ~np.isnan(mendekat_aman2)
print(f"Rute zona aman v2: {v2_ada.sum():,} dari {merah.sum():,} node merah | tanpa rute: {tanpa_rute_aman.sum():,} "
      f"({demand[tanpa_rute_aman].sum():,.0f} jiwa)")
for ambang in (TOLERANSI_MENDEKAT_PANTAI_M, 200.0):
    print(f"Rute sempat mendekati pantai > {ambang:.0f} m : TES rank-1 {(rank1_mendekat[merah & (rank1_tes >= 0)] > ambang).mean() * 100:.1f}% node | "
          f"zona aman v2 {(mendekat_aman2[v2_ada] > ambang).mean() * 100:.1f}% node")
print("Kelurahan dengan jiwa terbanyak yang tidak sempat 20 menit: "
      + ", ".join(f"{r.kelurahan} ({r.jiwa_tidak_sempat_20_mnt:,})" for r in celah.head(6).itertuples()))
tes_rank1 = [r[2] for r in route_rows]
pasangan_resmi = {(int(node_ids[a]), int(node_ids[b])) for a, b in kunci_arr[jalur_resmi]}
ruas_rute = [(min(int(p), int(q)), max(int(p), int(q))) for path in tes_rank1 for p, q in zip(path.split(",")[:-1], path.split(",")[1:])]
pasangan_resmi |= {(b, a) for a, b in pasangan_resmi}
print(f"Ruas rute TES rank-1 yang berada di jalur evakuasi resmi: {sum(r in pasangan_resmi for r in ruas_rute) / max(len(ruas_rute), 1) * 100:.1f}%")
if kel_tanpa_bangunan:
    print(f"Kelurahan tanpa jejak bangunan di zona merah (demand dibagi rata): {', '.join(kel_tanpa_bangunan)}")
if kel_tanpa_node_merah:
    print(f"Kelurahan KRB tanpa node zona merah (demand dibagi ke semua node): {', '.join(kel_tanpa_node_merah)}")
bukit_tes = fas[(fas["Jns_fasili"] == "TES") & fas["Nama_Fasum"].str.contains(r"^(?:Bukit|Gunung)", case=False)]
if len(bukit_tes):
    print(f"Perlu dicek: {len(bukit_tes)} titik berlabel TES tapi bernama bukit/gunung: "
          f"{', '.join(sorted(bukit_tes['Nama_Fasum'].unique()))}")
tidak = fas[fas["dipakai"] == 0]
if len(tidak):
    print("Fasilitas dikeluarkan dari routing:")
    for r in tidak.itertuples():
        print(f"  - {r.facility_id} {r.Nama_Fasum} ({judul(r.KEL)}): {r.alasan_tidak_dipakai}")
print(f"TES bersumber BPBD (cocok daftar resmi 2019): " + ", ".join(sorted(tes.loc[tes["sumber"] == "BPBD", "Nama_Fasum"])))
print(f"\nDatabase  : {DB_PATH} ({ukuran / 1024 / 1024:.2f} MB)")
print(f"SHA-256   : {sha}")
print(f"Paket     : {ZIP_PATH} ({os.path.getsize(ZIP_PATH) / 1024 / 1024:.2f} MB), manifest: {MANIFEST_PATH}, {MANIFEST_ANDROID_PATH}")
print(f"Versi     : {versi}")
print(f"Waktu     : {time.time() - start_total:.1f} detik")
print("=" * 80)
