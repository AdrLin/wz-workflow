# -*- coding: utf-8 -*-
"""
weryfikacja_kondygnacji.py — krok workflow: weryfikacja liczby kondygnacji
z EGiB na podstawie wysokości budynku obliczonej z LiDAR.

ETAP 1 (uruchomienie skryptu)
  • w warstwie 'budynki_parametry' dodaje pola:
      kond_nad_inw, kond_pod_inw   – wartości robocze (inwentaryzacja), edytowalne
      kond_nad_egib, kond_pod_egib – kopia oryginalnych wartości z EGiB (ślad do analizy)
      kond_status, kond_roznica_m  – wynik oszacowania
  • wypełnia *_inw wartościami z KONDYGNACJE_NADZIEMNE / KONDYGNACJE_PODZIEMNE
  • stosuje oszacowanie wysokościowe i koryguje *_inw
  • podświetla budynki podejrzane, włącza edycję warstwy
  • otwiera NIEMODALNY panel (dock) z listą budynków — QGIS pozostaje w pełni dostępny

ETAP 2 (przycisk „Zatwierdź” w panelu)
  • zapisuje edycję, przepisuje *_inw → KONDYGNACJE_* w 'budynki_parametry'
  • przenosi wartości do: budynki_w_obszarze, budynki_zgodne_z_funkcja,
    budynki_z_szer_elew_front, kopii projektowej budynki_EWGiB (gpkg w katalogu projektu)
    oraz do WARSTWY ŹRÓDŁOWEJ budynków wskazanej w kroku 0
  • przelicza powBrutto / sumaPowKondygNadziemnych (jeśli pola istnieją)
  • przelicza wskaźniki działek (S_POW_BRUTTO, S_POW_KOND, WIZ, WNIZ)
    w dzialki_ze_wskaznikami i granica_terenu_wskazniki — bez ponownej analizy PBC
"""

import json
from pathlib import Path

from qgis.core import (
    QgsProject, QgsField, QgsVectorLayer, QgsFeatureRequest, QgsSpatialIndex,
    QgsRuleBasedRenderer, QgsFillSymbol, QgsVectorDataProvider, QgsWkbTypes, Qgis,
)
from qgis.gui import QgsMapLayerComboBox
from qgis.PyQt.QtCore import Qt, QVariant
from qgis.PyQt.QtGui import QColor
from qgis.PyQt.QtWidgets import (
    QDockWidget, QWidget, QVBoxLayout, QHBoxLayout, QLabel, QPushButton,
    QTableWidget, QTableWidgetItem, QSpinBox, QCheckBox, QAbstractItemView,
    QHeaderView, QFormLayout,
)
from qgis.utils import iface

# =============================================================================
# KONFIGURACJA
# =============================================================================
WARSTWA_PARAMETRY = "budynki_parametry"
POLE_ID = "ID_BUDYNKU"
POLE_WYSOKOSC = "wysokosc"
POLE_NAD = "KONDYGNACJE_NADZIEMNE"
POLE_POD = "KONDYGNACJE_PODZIEMNE"
POLE_NAD_INW = "kond_nad_inw"
POLE_POD_INW = "kond_pod_inw"
POLE_NAD_EGIB = "kond_nad_egib"
POLE_POD_EGIB = "kond_pod_egib"
POLE_STATUS = "kond_status"
POLE_ROZNICA = "kond_roznica_m"

# Typowa wysokość budynku [m] wg liczby kondygnacji nadziemnych (min, max)
ZAKRES_WYSOKOSCI = {
    1: (4.0, 4.5),
    2: (6.5, 7.5),
}
# Dla 3+ kondygnacji ekstrapolacja od zakresu dla 2 kondygnacji
PRZYROST_MIN_NA_KONDYGNACJE = 2.5
PRZYROST_MAX_NA_KONDYGNACJE = 3.0

# Progi nadwyżki wysokości ponad górną granicę zakresu [m]
PROG_OK = 0.5          # do 0.5 m  → zgodne
PROG_PIWNICA = 1.5     # 0.5–1.5 m → prawdopodobnie piwnica (podziemna +1)
PROG_KONDYGNACJA = 2.5  # 1.5–2.5 m → prawdopodobnie dodatkowa nadziemna (+1)
                        # > 2.5 m   → podejrzane, bez automatycznej korekty

# Warstwy pochodne, do których przenosimy wynik (dopasowanie po ID_BUDYNKU)
WARSTWY_DOCELOWE = [
    "budynki_w_obszarze",
    "budynki_zgodne_z_funkcja",
    "budynki_z_szer_elew_front",
]
# Kopia projektowa warstwy budynków (tworzona w kroku 0)
WARSTWA_KOPIA_PROJEKTU = "budynki_EWGiB"

# Warstwy wskaźników do przeliczenia: (warstwa wskaźników)
WARSTWY_WSKAZNIKOW = ["dzialki_ze_wskaznikami", "granica_terenu_wskazniki"]
WARSTWA_BUDYNKOW_WSKAZNIKI = "budynki_w_obszarze"
PROG_PROCENT_WSKAZNIKI = 0.1   # jak w oblicz_wskazniki_dzialek.py

# Klucze w pliku projektu (zapisywane w kroku 0)
PROJ_SCOPE = "WZWorkflow"
KEY_ZRODLO_ID = "budynki_zrodlo_id"
KEY_MAPOWANIE = "budynki_mapowanie_pol"
KEY_ZATWIERDZONE = "kondygnacje_zatwierdzone"

STATUS_OK = "OK"
STATUS_PIWNICA = "PIWNICA?"
STATUS_NADZIEMNA = "KOND_NADZ?"
STATUS_ZA_WYSOKI = "ZA_WYSOKI"
STATUS_ZA_NISKI = "ZA_NISKI"
STATUS_BRAK = "BRAK_WYSOKOSCI"

KOLORY_STATUSU = {
    STATUS_PIWNICA: "255,165,0,160",
    STATUS_NADZIEMNA: "230,30,30,170",
    STATUS_ZA_WYSOKI: "160,32,240,170",
    STATUS_ZA_NISKI: "30,120,255,170",
    STATUS_BRAK: "150,150,150,120",
}

DOCK_OBJECT_NAME = "WZWeryfikacjaKondygnacjiDock"


# =============================================================================
# FUNKCJE POMOCNICZE
# =============================================================================
def _warstwa(nazwa):
    lyr = QgsProject.instance().mapLayersByName(nazwa)
    return lyr[0] if lyr else None


def _katalog_projektu():
    sciezka = QgsProject.instance().fileName()
    return Path(sciezka).parent if sciezka else None


def _int(wartosc, domyslna):
    try:
        if wartosc is None or wartosc == "" or str(wartosc).upper() == "NULL":
            return domyslna
        return int(float(wartosc))
    except (ValueError, TypeError):
        return domyslna


def _float(wartosc):
    try:
        if wartosc is None or str(wartosc).upper() == "NULL":
            return None
        return float(wartosc)
    except (ValueError, TypeError):
        return None


def _zakres_wysokosci(nad):
    nad = max(1, nad)
    if nad in ZAKRES_WYSOKOSCI:
        return ZAKRES_WYSOKOSCI[nad]
    lo2, hi2 = ZAKRES_WYSOKOSCI[2]
    n = nad - 2
    return (lo2 + n * PRZYROST_MIN_NA_KONDYGNACJE,
            hi2 + n * PRZYROST_MAX_NA_KONDYGNACJE)


def oszacuj(wysokosc, nad, pod):
    """Zwraca (nad_inw, pod_inw, status, roznica_m)."""
    if wysokosc is None or wysokosc <= 0:
        return nad, pod, STATUS_BRAK, None
    lo, hi = _zakres_wysokosci(nad)
    nadwyzka = wysokosc - hi
    if wysokosc < lo - PROG_OK:
        return nad, pod, STATUS_ZA_NISKI, round(wysokosc - lo, 2)
    if nadwyzka <= PROG_OK:
        return nad, pod, STATUS_OK, round(nadwyzka, 2)
    if nadwyzka <= PROG_PIWNICA:
        if pod >= 1:
            # piwnica jest już w EGiB — nadwyżka wyjaśniona
            return nad, pod, STATUS_OK, round(nadwyzka, 2)
        return nad, pod + 1, STATUS_PIWNICA, round(nadwyzka, 2)
    if nadwyzka <= PROG_KONDYGNACJA:
        # dolna kondygnacja słabo zagłębiona → nadziemna.
        # Jeśli EGiB wykazuje ją jako podziemną, przenosimy ją do nadziemnych.
        return nad + 1, max(0, pod - 1), STATUS_NADZIEMNA, round(nadwyzka, 2)
    return nad, pod, STATUS_ZA_WYSOKI, round(nadwyzka, 2)


def _capability_zmiany_atrybutow():
    try:
        return QgsVectorDataProvider.Capability.ChangeAttributeValues
    except AttributeError:
        return QgsVectorDataProvider.ChangeAttributeValues


def _mozna_edytowac(layer):
    try:
        return bool(layer.dataProvider().capabilities() & _capability_zmiany_atrybutow())
    except Exception:
        return False


def _wartosc_dla_pola(layer, idx, n):
    """Liczba w typie zgodnym z polem (tekst dla pól tekstowych)."""
    pole = layer.fields().at(idx)
    try:
        tekstowe = pole.type() == QVariant.String
    except Exception:
        tekstowe = False
    if not tekstowe:
        tekstowe = "char" in pole.typeName().lower() or "string" in pole.typeName().lower()
    return str(n) if tekstowe else int(n)


def _dodaj_pola(layer, definicje):
    """definicje: lista (nazwa, QVariant.typ). Dodaje brakujące pola przez provider."""
    istniejace = layer.fields().names()
    nowe = []
    for nazwa, typ in definicje:
        if nazwa not in istniejace:
            pole = QgsField(nazwa, typ)
            if typ == QVariant.Double:
                pole.setLength(10)
                pole.setPrecision(2)
            nowe.append(pole)
    if nowe:
        layer.dataProvider().addAttributes(nowe)
        layer.updateFields()


def _gpkg_zaplecza(layer):
    """Dla warstwy memory zwraca warstwę z pliku <katalog>/<nazwa>.gpkg, jeśli istnieje."""
    if layer.providerType() != "memory":
        return None
    katalog = _katalog_projektu()
    if not katalog:
        return None
    plik = katalog / f"{layer.name()}.gpkg"
    if not plik.exists():
        return None
    gl = QgsVectorLayer(f"{plik}|layername={layer.name()}", layer.name(), "ogr")
    return gl if gl.isValid() else None


def aktualizuj_kondygnacje(layer, mapa, pole_id=POLE_ID, pole_nad=POLE_NAD,
                           pole_pod=POLE_POD, pochodne=True):
    """
    mapa: {str(ID_BUDYNKU): (nad, pod)}
    Zwraca (liczba_zmienionych, komunikat_bledu | None).
    """
    f = layer.fields()
    i_id, i_nad, i_pod = f.indexFromName(pole_id), f.indexFromName(pole_nad), f.indexFromName(pole_pod)
    if min(i_id, i_nad, i_pod) < 0:
        return 0, f"brak pól {pole_id}/{pole_nad}/{pole_pod}"
    if not _mozna_edytowac(layer):
        return 0, "warstwa nie pozwala na edycję atrybutów"

    i_pz = f.indexFromName("powierzchnia_zabudowy")
    i_brutto = f.indexFromName("powBrutto")
    i_suma = f.indexFromName("sumaPowKondygNadziemnych")

    byla_w_edycji = layer.isEditable()
    if not byla_w_edycji and not layer.startEditing():
        return 0, "nie udało się włączyć edycji"

    zmienione = 0
    for feat in layer.getFeatures():
        klucz = str(feat[i_id])
        if klucz not in mapa:
            continue
        nad, pod = mapa[klucz]
        stare_nad = _int(feat[i_nad], None)
        stare_pod = _int(feat[i_pod], None)
        if stare_nad == nad and stare_pod == pod:
            continue
        layer.changeAttributeValue(feat.id(), i_nad, _wartosc_dla_pola(layer, i_nad, nad))
        layer.changeAttributeValue(feat.id(), i_pod, _wartosc_dla_pola(layer, i_pod, pod))
        if pochodne and (i_brutto >= 0 or i_suma >= 0):
            pz = _float(feat[i_pz]) if i_pz >= 0 else None
            if pz is None and feat.hasGeometry():
                pz = feat.geometry().area()
            if pz is not None:
                if i_brutto >= 0:
                    layer.changeAttributeValue(feat.id(), i_brutto, round(pz * (nad + pod), 2))
                if i_suma >= 0:
                    layer.changeAttributeValue(feat.id(), i_suma, round(pz * nad, 2))
        zmienione += 1

    if byla_w_edycji:
        # warstwa była edytowana przez użytkownika — zostawiamy w buforze
        return zmienione, None
    if not layer.commitChanges():
        bledy = "; ".join(layer.commitErrors())
        layer.rollBack()
        return 0, f"błąd zapisu: {bledy}"

    # warstwa memory z kopią w gpkg — aktualizuj też plik
    gl = _gpkg_zaplecza(layer)
    if gl is not None:
        aktualizuj_kondygnacje(gl, mapa, pole_id, pole_nad, pole_pod, pochodne)
    return zmienione, None


def przelicz_wskazniki():
    """Przelicza S_POW_BRUTTO, S_POW_KOND, WIZ, WNIZ w warstwach wskaźników."""
    budynki = _warstwa(WARSTWA_BUDYNKOW_WSKAZNIKI)
    if budynki is None:
        return [f"brak warstwy {WARSTWA_BUDYNKOW_WSKAZNIKI} — wskaźniki nieprzeliczone"]

    bud_feats = {ft.id(): ft for ft in budynki.getFeatures()}
    indeks = QgsSpatialIndex()
    for ft in bud_feats.values():
        if ft.hasGeometry():
            indeks.addFeature(ft)

    raport = []
    for nazwa in WARSTWY_WSKAZNIKOW:
        lyr = _warstwa(nazwa)
        if lyr is None:
            continue
        f = lyr.fields()
        idx = {n: f.indexFromName(n) for n in
               ["S_POW_BRUTTO", "S_POW_KOND", "WIZ", "WNIZ", "POLE_EWIDENCYJNE"]}
        if idx["S_POW_BRUTTO"] < 0 or idx["S_POW_KOND"] < 0:
            raport.append(f"{nazwa}: brak pól S_POW_* — pominięto")
            continue
        if not lyr.isEditable() and not lyr.startEditing():
            raport.append(f"{nazwa}: nie można edytować")
            continue

        zmienione = 0
        for dz in lyr.getFeatures():
            geom_d = dz.geometry()
            if geom_d is None or geom_d.isEmpty():
                continue
            suma_brutto = 0.0
            suma_kond = 0.0
            for bid in indeks.intersects(geom_d.boundingBox()):
                bud = bud_feats[bid]
                geom_b = bud.geometry()
                if not geom_b.intersects(geom_d):
                    continue
                czesc = geom_b.intersection(geom_d)
                if (not czesc or geom_b.area() == 0
                        or czesc.area() / geom_b.area() < PROG_PROCENT_WSKAZNIKI):
                    continue
                if (QgsWkbTypes.geometryType(czesc.wkbType())
                        != QgsWkbTypes.GeometryType.PolygonGeometry or czesc.area() <= 0):
                    continue
                pow_ = czesc.area()
                nad = _int(bud[POLE_NAD], 1) or 1
                pod = _int(bud[POLE_POD], 0) or 0
                suma_kond += pow_ * nad
                suma_brutto += pow_ * (nad + pod)

            stare_b = _float(dz[idx["S_POW_BRUTTO"]]) or 0.0
            stare_k = _float(dz[idx["S_POW_KOND"]]) or 0.0
            if abs(stare_b - suma_brutto) < 0.01 and abs(stare_k - suma_kond) < 0.01:
                continue
            lyr.changeAttributeValue(dz.id(), idx["S_POW_BRUTTO"], suma_brutto)
            lyr.changeAttributeValue(dz.id(), idx["S_POW_KOND"], suma_kond)
            pole = _float(dz[idx["POLE_EWIDENCYJNE"]]) if idx["POLE_EWIDENCYJNE"] >= 0 else None
            if pole:
                if idx["WIZ"] >= 0:
                    lyr.changeAttributeValue(dz.id(), idx["WIZ"], round(suma_brutto / pole, 2))
                if idx["WNIZ"] >= 0:
                    lyr.changeAttributeValue(dz.id(), idx["WNIZ"], round(suma_kond / pole, 2))
            zmienione += 1

        if lyr.commitChanges():
            raport.append(f"{nazwa}: przeliczono {zmienione} działek")
            gl = _gpkg_zaplecza(lyr)
            if gl is not None:
                raport.append(f"  ⚠️ {nazwa} jest warstwą memory — plik gpkg nieaktualny")
        else:
            raport.append(f"{nazwa}: błąd zapisu {'; '.join(lyr.commitErrors())}")
            lyr.rollBack()
    return raport


def _renderer_podswietlenia():
    bazowy = QgsFillSymbol.createSimple({
        "color": "0,0,0,0", "outline_color": "80,80,80,200", "outline_width": "0.2"})
    root = QgsRuleBasedRenderer.Rule(None)
    for status, kolor in KOLORY_STATUSU.items():
        sym = QgsFillSymbol.createSimple({
            "color": kolor, "outline_color": "0,0,0,255", "outline_width": "0.5"})
        root.appendChild(QgsRuleBasedRenderer.Rule(
            sym, 0, 0, f"\"{POLE_STATUS}\" = '{status}'", status))
    reszta = QgsRuleBasedRenderer.Rule(bazowy, 0, 0, "ELSE", STATUS_OK)
    reszta.setIsElse(True)
    root.appendChild(reszta)
    return QgsRuleBasedRenderer(root)


# =============================================================================
# ETAP 1 — przygotowanie warstwy i oszacowanie
# =============================================================================
def przygotuj_warstwe(layer):
    _dodaj_pola(layer, [
        (POLE_NAD_INW, QVariant.Int), (POLE_POD_INW, QVariant.Int),
        (POLE_NAD_EGIB, QVariant.Int), (POLE_POD_EGIB, QVariant.Int),
        (POLE_STATUS, QVariant.String), (POLE_ROZNICA, QVariant.Double),
    ])
    f = layer.fields()
    i = {n: f.indexFromName(n) for n in [
        POLE_NAD, POLE_POD, POLE_WYSOKOSC, POLE_NAD_INW, POLE_POD_INW,
        POLE_NAD_EGIB, POLE_POD_EGIB, POLE_STATUS, POLE_ROZNICA]}

    zmiany = {}
    statystyka = {}
    for feat in layer.getFeatures():
        # oryginał z EGiB zapamiętujemy tylko raz (przy pierwszym uruchomieniu)
        nad_egib = _int(feat[i[POLE_NAD_EGIB]], None)
        pod_egib = _int(feat[i[POLE_POD_EGIB]], None)
        nad = _int(feat[i[POLE_NAD]], 1)
        pod = _int(feat[i[POLE_POD]], 0)
        if nad_egib is None:
            nad_egib, pod_egib = nad, pod

        h = _float(feat[i[POLE_WYSOKOSC]]) if i[POLE_WYSOKOSC] >= 0 else None
        nad_inw, pod_inw, status, roznica = oszacuj(h, nad, pod)
        statystyka[status] = statystyka.get(status, 0) + 1
        zmiany[feat.id()] = {
            i[POLE_NAD_INW]: nad_inw, i[POLE_POD_INW]: pod_inw,
            i[POLE_NAD_EGIB]: nad_egib, i[POLE_POD_EGIB]: pod_egib,
            i[POLE_STATUS]: status, i[POLE_ROZNICA]: roznica,
        }
    layer.dataProvider().changeAttributeValues(zmiany)
    layer.reload()
    return statystyka


# =============================================================================
# PANEL (NIEMODALNY DOCK)
# =============================================================================
class WeryfikacjaKondygnacjiDock(QDockWidget):

    KOLUMNY = ["ID budynku", "Wys. [m]", "EGiB n/p", "Nadz. inw", "Podz. inw", "Status"]

    def __init__(self, layer, statystyka, callback=None):
        super().__init__("Weryfikacja kondygnacji", iface.mainWindow())
        self.setObjectName(DOCK_OBJECT_NAME)
        self.layer = layer
        self.callback = callback
        self._oryginalny_renderer = layer.renderer().clone() if layer.renderer() else None
        self._blokuj_sygnaly = False

        w = QWidget()
        lay = QVBoxLayout(w)

        opis = ", ".join(f"{k}: {v}" for k, v in sorted(statystyka.items()))
        self.info = QLabel(
            f"<b>Wynik oszacowania:</b> {opis}<br>"
            "Kliknij wiersz, by przybliżyć budynek. Wartości <i>inw</i> edytuj w tabeli "
            "albo w tabeli atrybutów / formularzu QGIS — warstwa jest w edycji.")
        self.info.setWordWrap(True)
        lay.addWidget(self.info)

        self.tylko_podejrzane = QCheckBox("Pokaż tylko podejrzane")
        self.tylko_podejrzane.setChecked(True)
        self.tylko_podejrzane.toggled.connect(self.wypelnij_tabele)
        lay.addWidget(self.tylko_podejrzane)

        self.tabela = QTableWidget(0, len(self.KOLUMNY))
        self.tabela.setHorizontalHeaderLabels(self.KOLUMNY)
        self.tabela.setSelectionBehavior(QAbstractItemView.SelectionBehavior.SelectRows)
        self.tabela.setEditTriggers(QAbstractItemView.EditTrigger.NoEditTriggers)
        self.tabela.horizontalHeader().setSectionResizeMode(QHeaderView.ResizeMode.ResizeToContents)
        self.tabela.cellClicked.connect(self.przybliz)
        lay.addWidget(self.tabela)

        form = QFormLayout()
        self.combo_zrodlo = QgsMapLayerComboBox()
        try:
            from qgis.core import QgsMapLayerProxyModel
            try:
                self.combo_zrodlo.setFilters(QgsMapLayerProxyModel.Filter.PolygonLayer)
            except AttributeError:
                self.combo_zrodlo.setFilters(QgsMapLayerProxyModel.PolygonLayer)
        except Exception:
            try:
                self.combo_zrodlo.setFilters(Qgis.LayerFilter.PolygonLayer)
            except Exception:
                pass
        self.combo_zrodlo.setAllowEmptyLayer(True)
        self._ustaw_domyslne_zrodlo()
        form.addRow("Warstwa źródłowa budynków:", self.combo_zrodlo)
        lay.addLayout(form)

        przyciski = QHBoxLayout()
        self.btn_zatwierdz = QPushButton("✅ Zatwierdź")
        self.btn_zatwierdz.clicked.connect(self.zatwierdz)
        self.btn_anuluj = QPushButton("✖ Anuluj")
        self.btn_anuluj.clicked.connect(self.anuluj)
        przyciski.addWidget(self.btn_zatwierdz)
        przyciski.addWidget(self.btn_anuluj)
        lay.addLayout(przyciski)

        self.setWidget(w)

        # podświetlenie + edycja
        layer.setRenderer(_renderer_podswietlenia())
        layer.triggerRepaint()
        iface.layerTreeView().refreshLayerSymbology(layer.id())
        if not layer.isEditable():
            layer.startEditing()
        layer.attributeValueChanged.connect(self._zmiana_w_warstwie)

        self.wypelnij_tabele()

    # ------------------------------------------------------------------ źródło
    def _ustaw_domyslne_zrodlo(self):
        proj = QgsProject.instance()
        zrodlo_id, ok = proj.readEntry(PROJ_SCOPE, KEY_ZRODLO_ID, "")
        if ok and zrodlo_id and proj.mapLayer(zrodlo_id):
            self.combo_zrodlo.setLayer(proj.mapLayer(zrodlo_id))
            return
        # projekt sprzed zmiany: zgadujemy — warstwa budynków, która NIE jest
        # kopią projektową i nie jest warstwą wynikową workflow
        pomijane = set(WARSTWY_DOCELOWE + [WARSTWA_PARAMETRY, "budynki_z_predykcjami"])
        katalog = _katalog_projektu()
        for lyr in proj.mapLayers().values():
            if not isinstance(lyr, QgsVectorLayer) or lyr.name() in pomijane:
                continue
            if "budyn" not in lyr.name().lower():
                continue
            if katalog and str(katalog) in lyr.source():
                continue
            self.combo_zrodlo.setLayer(lyr)
            return
        self.combo_zrodlo.setLayer(None)

    # ------------------------------------------------------------------ tabela
    def _pola(self):
        f = self.layer.fields()
        return {n: f.indexFromName(n) for n in [
            POLE_ID, POLE_WYSOKOSC, POLE_NAD_EGIB, POLE_POD_EGIB,
            POLE_NAD_INW, POLE_POD_INW, POLE_STATUS]}

    def wypelnij_tabele(self):
        i = self._pola()
        self._blokuj_sygnaly = True
        self.tabela.setRowCount(0)
        for feat in self.layer.getFeatures():
            status = feat[i[POLE_STATUS]]
            if self.tylko_podejrzane.isChecked() and status == STATUS_OK:
                continue
            r = self.tabela.rowCount()
            self.tabela.insertRow(r)
            item_id = QTableWidgetItem(str(feat[i[POLE_ID]]))
            item_id.setData(Qt.ItemDataRole.UserRole, feat.id())
            self.tabela.setItem(r, 0, item_id)
            h = _float(feat[i[POLE_WYSOKOSC]]) if i[POLE_WYSOKOSC] >= 0 else None
            self.tabela.setItem(r, 1, QTableWidgetItem("—" if h is None else f"{h:.2f}"))
            self.tabela.setItem(r, 2, QTableWidgetItem(
                f"{_int(feat[i[POLE_NAD_EGIB]], '?')}/{_int(feat[i[POLE_POD_EGIB]], '?')}"))
            for kol, pole in ((3, POLE_NAD_INW), (4, POLE_POD_INW)):
                spin = QSpinBox()
                spin.setRange(0, 60)
                spin.setValue(_int(feat[i[pole]], 0))
                spin.valueChanged.connect(
                    lambda v, fid=feat.id(), idx=i[pole]: self._zmiana_w_tabeli(fid, idx, v))
                self.tabela.setCellWidget(r, kol, spin)
            item_st = QTableWidgetItem(str(status))
            if status in KOLORY_STATUSU:
                rgb = [int(x) for x in KOLORY_STATUSU[status].split(",")[:3]]
                item_st.setBackground(QColor(*rgb, 90))
            self.tabela.setItem(r, 5, item_st)
        self._blokuj_sygnaly = False

    def _zmiana_w_tabeli(self, fid, idx, wartosc):
        if self._blokuj_sygnaly:
            return
        if not self.layer.isEditable():
            self.layer.startEditing()
        self._blokuj_sygnaly = True
        self.layer.changeAttributeValue(fid, idx, int(wartosc))
        self._blokuj_sygnaly = False

    def _zmiana_w_warstwie(self, fid, idx, wartosc):
        # edycja w tabeli atrybutów QGIS → odśwież spinbox w panelu
        if self._blokuj_sygnaly:
            return
        i = self._pola()
        kol = {i[POLE_NAD_INW]: 3, i[POLE_POD_INW]: 4}.get(idx)
        if kol is None:
            return
        for r in range(self.tabela.rowCount()):
            if self.tabela.item(r, 0).data(Qt.ItemDataRole.UserRole) == fid:
                spin = self.tabela.cellWidget(r, kol)
                self._blokuj_sygnaly = True
                spin.setValue(_int(wartosc, 0))
                self._blokuj_sygnaly = False
                break

    def przybliz(self, wiersz, _kol):
        fid = self.tabela.item(wiersz, 0).data(Qt.ItemDataRole.UserRole)
        canvas = iface.mapCanvas()
        self.layer.selectByIds([fid])
        canvas.zoomToFeatureIds(self.layer, [fid])
        if canvas.scale() < 500:
            canvas.zoomScale(500)
        canvas.flashFeatureIds(self.layer, [fid])

    # --------------------------------------------------------------- akcje
    def _przywroc_renderer(self):
        if self._oryginalny_renderer is not None:
            self.layer.setRenderer(self._oryginalny_renderer.clone())
            self.layer.triggerRepaint()
            iface.layerTreeView().refreshLayerSymbology(self.layer.id())

    def _zamknij(self):
        try:
            self.layer.attributeValueChanged.disconnect(self._zmiana_w_warstwie)
        except Exception:
            pass
        self.layer.removeSelection()
        iface.removeDockWidget(self)
        self.deleteLater()
        if getattr(iface.mainWindow(), "_wz_kond_dock", None) is self:
            iface.mainWindow()._wz_kond_dock = None

    def anuluj(self):
        if self.layer.isEditable():
            self.layer.rollBack()
        self._przywroc_renderer()
        self._zamknij()
        iface.messageBar().pushInfo("Weryfikacja kondygnacji",
                                    "Anulowano — nie zmieniono KONDYGNACJE_* w żadnej warstwie.")

    def zatwierdz(self):
        raport = []
        lyr = self.layer

        # 1. zapis edycji użytkownika
        if lyr.isEditable() and not lyr.commitChanges():
            iface.messageBar().pushCritical(
                "Weryfikacja kondygnacji",
                "Błąd zapisu budynki_parametry: " + "; ".join(lyr.commitErrors()))
            return

        # 2. mapa ID → (nad, pod)
        i = self._pola()
        mapa = {}
        for feat in lyr.getFeatures():
            nad = max(0, _int(feat[i[POLE_NAD_INW]], 1))
            pod = max(0, _int(feat[i[POLE_POD_INW]], 0))
            mapa[str(feat[i[POLE_ID]])] = (nad, pod)

        # 3. budynki_parametry
        n, blad = aktualizuj_kondygnacje(lyr, mapa)  # + powBrutto / sumaPowKondygNadziemnych
        raport.append(f"{WARSTWA_PARAMETRY}: {blad or f'zmieniono {n}'}")

        # 4. warstwy pochodne + kopia projektowa
        zrodlo = self.combo_zrodlo.currentLayer()
        zrodlo_id = zrodlo.id() if zrodlo else None
        katalog = _katalog_projektu()
        for nazwa in WARSTWY_DOCELOWE + [WARSTWA_KOPIA_PROJEKTU]:
            for w in QgsProject.instance().mapLayersByName(nazwa):
                if w.id() == zrodlo_id:
                    continue  # źródło obsłużone niżej, z mapowaniem pól
                if nazwa == WARSTWA_KOPIA_PROJEKTU and katalog and str(katalog) not in w.source():
                    continue  # to nie kopia projektowa, tylko inna warstwa o tej nazwie
                n, blad = aktualizuj_kondygnacje(w, mapa)
                raport.append(f"{nazwa}: {blad or f'zmieniono {n}'}")

        # 5. warstwa źródłowa (z mapowaniem pól z kroku 0)
        if zrodlo is not None:
            mapowanie_txt, _ = QgsProject.instance().readEntry(PROJ_SCOPE, KEY_MAPOWANIE, "")
            try:
                mapowanie = json.loads(mapowanie_txt) if mapowanie_txt else {}
            except ValueError:
                mapowanie = {}
            p_id = mapowanie.get(POLE_ID) or POLE_ID
            p_nad = mapowanie.get(POLE_NAD) or POLE_NAD
            p_pod = mapowanie.get(POLE_POD) or POLE_POD
            n, blad = aktualizuj_kondygnacje(zrodlo, mapa, p_id, p_nad, p_pod, pochodne=True)
            if blad:
                raport.append(f"ŹRÓDŁO {zrodlo.name()}: ⚠️ {blad}")
            elif zrodlo.isEditable():
                raport.append(f"ŹRÓDŁO {zrodlo.name()}: zmieniono {n} — warstwa była w edycji, "
                              "ZAPISZ ją ręcznie")
            else:
                raport.append(f"ŹRÓDŁO {zrodlo.name()}: zmieniono {n}")
        else:
            raport.append("ŹRÓDŁO: nie wskazano — pominięto")

        # 6. wskaźniki działek
        raport.extend(przelicz_wskazniki())

        QgsProject.instance().writeEntry(PROJ_SCOPE, KEY_ZATWIERDZONE, "1")
        self._przywroc_renderer()
        self._zamknij()

        tekst = "\n".join(raport)
        print("\n=== WERYFIKACJA KONDYGNACJI — ZATWIERDZONO ===\n" + tekst)
        iface.messageBar().pushSuccess(
            "Weryfikacja kondygnacji",
            "Zapisano kondygnacje i przeliczono wskaźniki (szczegóły w konsoli Pythona).")
        if self.callback:
            try:
                self.callback(tekst)
            except Exception as e:
                print(f"⚠️ Callback workflow: {e}")

    def closeEvent(self, event):
        # zamknięcie krzyżykiem = anulowanie, żeby nie zostawić warstwy w edycji
        if self.layer.isEditable():
            self.layer.rollBack()
        self._przywroc_renderer()
        super().closeEvent(event)


# =============================================================================
# START
# =============================================================================
def uruchom(callback=None):
    layer = _warstwa(WARSTWA_PARAMETRY)
    if layer is None:
        iface.messageBar().pushCritical("Weryfikacja kondygnacji",
                                        f"Brak warstwy '{WARSTWA_PARAMETRY}'.")
        return None
    brak = [p for p in (POLE_ID, POLE_NAD, POLE_POD, POLE_WYSOKOSC)
            if layer.fields().indexFromName(p) < 0]
    if brak:
        iface.messageBar().pushCritical("Weryfikacja kondygnacji",
                                        f"Brak pól w {WARSTWA_PARAMETRY}: {', '.join(brak)}")
        return None

    # zamknij poprzedni panel, jeśli otwarty
    stary = getattr(iface.mainWindow(), "_wz_kond_dock", None)
    if stary is not None:
        try:
            stary.anuluj()
        except Exception:
            pass

    if layer.isEditable():
        layer.commitChanges()
    statystyka = przygotuj_warstwe(layer)
    print(f"Weryfikacja kondygnacji — wynik oszacowania: {statystyka}")

    dock = WeryfikacjaKondygnacjiDock(layer, statystyka, callback)
    iface.addDockWidget(Qt.DockWidgetArea.RightDockWidgetArea, dock)
    iface.mainWindow()._wz_kond_dock = dock   # referencja — chroni przed GC
    iface.setActiveLayer(layer)
    return dock


# callback może zostać wstrzyknięty przez workflow (runpy init_globals)
uruchom(globals().get("WZ_KOND_CALLBACK"))
