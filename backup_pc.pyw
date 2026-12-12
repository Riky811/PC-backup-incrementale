#!/usr/bin/env python3
"""Backup incrementale: copia su disco esterno solo i file nuovi o più recenti.

Include tutte le sottocartelle e, prima di creare una cartella, cerca sul disco
una cartella gemella già esistente. Solo libreria standard. Non cancella e non
sposta mai nulla sul disco.
"""

import fnmatch
import hashlib
import json
import os
import queue
import re
import shutil
import stat
import sys
import tempfile
import threading
import time
import tkinter as tk
from collections import Counter
from datetime import datetime
from pathlib import Path
from tkinter import filedialog, messagebox, ttk

AQUI = os.path.dirname(os.path.abspath(__file__))
CONFIG = Path.home() / ".backup_pc.json"
MAPPA = ".backup_mappa.json"          # cartella PC -> cartella sul disco
TOLLERANZA = 2.0                      # secondi: risoluzione di FAT/exFAT
BLOCCO = 4 * 1024 * 1024
ESCLUSI = ("~$*", "thumbs.db", "desktop.ini", ".bk_*.tmp", MAPPA)
SISTEMA = {"$recycle.bin", "recycler", "system volume information", "_log_backup",
           ".trashes", ".spotlight-v100", ".fseventsd"}
TAG_GIUNZIONE = 0xA0000003
LIMITE_FILE = 259                     # percorso completo (MAX_PATH di Windows)
LIMITE_CARTELLA = 217                 # 259 meno un margine di 42 caratteri per file futuri
LIMITE_NOME = 255                     # singolo nome su NTFS/exFAT


class Annullato(Exception):
    pass


# ---------------------------------------------------------------- nomi lunghi

def misura(testo):
    """Lunghezza come la conta Windows (unità UTF-16)."""
    return len(testo.encode("utf-16-le", "surrogatepass")) // 2


def marchio(nome):
    return hashlib.sha1(nome.casefold().encode("utf-8", "surrogatepass")).hexdigest()[:6]


def coda(nome, e_file):
    """Parte che sopravvive al taglio: codice univoco ed estensione."""
    estensione = os.path.splitext(nome)[1] if e_file else ""
    if misura(estensione) > 16:
        estensione = ""
    return "~" + marchio(nome) + estensione, estensione


def accorcia(nome, lunghezza, e_file):
    """Taglia la fine del nome. Il risultato dipende solo da nome e lunghezza."""
    fine, estensione = coda(nome, e_file)
    inizio = nome[:len(nome) - len(estensione)]
    while inizio and misura(inizio) + misura(fine) > lunghezza:
        inizio = inizio[:-1]
    return inizio.rstrip(" .") + fine


def equivalente(presenti, nome, e_file):
    """Nome già sul disco che corrisponde a 'nome', intero o accorciato."""
    basso = nome.casefold()
    for p in presenti:
        if p.casefold() == basso:
            return p
    fine = coda(nome, e_file)[0].casefold()
    for p in sorted(presenti):
        q = p.casefold()
        if q.endswith(fine) and basso.startswith(q[:-len(fine)]):
            return p
    return None


class Accorciatore:
    """Accorcia i soli nomi non ancora presenti sul disco, dal più lungo."""

    def __init__(self, radice, esistenti):
        self.testa = misura(radice.rstrip("\\/")) + 1
        self.esistenti = esistenti    # percorsi relativi in minuscolo
        self.nodi = {}                # percorso logico -> nodo

    def _catena(self, rel, e_file):
        parti = rel.split("/") if rel else []
        catena = []
        for i, nome in enumerate(parti):
            prefisso = "/".join(parti[:i + 1])
            if prefisso not in self.nodi:
                file = e_file and i == len(parti) - 1
                fisso = prefisso.casefold() in self.esistenti
                attuale = nome
                if not fisso and misura(nome) > LIMITE_NOME:
                    attuale = accorcia(nome, LIMITE_NOME, file)
                self.nodi[prefisso] = {"nome": attuale, "originale": nome,
                                       "file": file, "fisso": fisso}
            catena.append(self.nodi[prefisso])
        return catena

    def fisico(self, rel):
        return "/".join(n["nome"] for n in self._catena(rel, False))

    def eccesso(self, rel, e_file):
        limite = LIMITE_FILE if e_file else LIMITE_CARTELLA
        return self.testa + misura(self.fisico(rel)) - limite

    def adatta(self, rel, e_file):
        catena = self._catena(rel, e_file)
        while (troppo := self.eccesso(rel, e_file)) > 0:
            minimi = [(n, min(misura(n["originale"]),
                              8 + misura(coda(n["originale"], n["file"])[0])))
                      for n in catena if not n["fisso"]]
            riducibili = [(n, m) for n, m in minimi if misura(n["nome"]) > m]
            if not riducibili:
                return
            nodo, minimo = max(riducibili, key=lambda x: misura(x[0]["nome"]))
            nuovo = accorcia(nodo["originale"],
                             max(minimo, misura(nodo["nome"]) - troppo), nodo["file"])
            if misura(nuovo) >= misura(nodo["nome"]):
                return
            nodo["nome"] = nuovo


# ---------------------------------------------------------------- percorsi

def lungo(percorso):
    """Su Windows supera il limite di 260 caratteri."""
    p = os.path.abspath(percorso)
    if os.name != "nt" or p.startswith("\\\\?\\"):
        return p
    if p.startswith("\\\\"):
        return "\\\\?\\UNC\\" + p[2:]
    return "\\\\?\\" + p


def contiene(padre, figlio):
    a = os.path.normcase(os.path.realpath(padre))
    b = os.path.normcase(os.path.realpath(figlio))
    try:
        return os.path.commonpath([a, b]) == a
    except ValueError:                # unità diverse
        return False


def collegamento(percorso):
    """Collegamenti simbolici e giunzioni: da saltare (rischio di cicli)."""
    if os.path.islink(percorso):
        return True
    try:
        return getattr(os.lstat(percorso), "st_reparse_tag", 0) == TAG_GIUNZIONE
    except OSError:
        return False


def chiave(percorso):
    return os.path.normcase(os.path.abspath(percorso))


def unisci(base, nome):
    """Percorsi relativi sul disco: sempre con '/', '' = radice."""
    return f"{base}/{nome}" if base else nome


def reale(radice, rel):
    return os.path.join(radice, *rel.split("/")) if rel else radice


def relativo(radice, percorso):
    r = os.path.relpath(percorso, radice).replace(os.sep, "/")
    return "" if r == "." else r


def componenti(percorso):
    """Nomi delle cartelle, in minuscolo, senza unità."""
    senza = os.path.splitdrive(os.path.abspath(percorso))[1]
    return [c.casefold() for c in senza.replace("\\", "/").split("/") if c]


# ---------------------------------------------------------------- scansione

def scansiona(radice, annulla, errore, salta=()):
    """{relativo: ([(nome, stat)], [sottocartelle])} per tutto l'albero."""
    albero = {}
    pila = [""]
    while pila:
        if annulla.is_set():
            raise Annullato
        rel = pila.pop()
        files, sotto = [], []
        try:
            with os.scandir(lungo(reale(radice, rel))) as voci:
                for v in voci:
                    try:
                        if v.is_dir(follow_symlinks=False):
                            if v.name.casefold() not in salta and not collegamento(v.path):
                                sotto.append(v.name)
                        elif v.is_file(follow_symlinks=False):
                            if not any(fnmatch.fnmatch(v.name.lower(), m) for m in ESCLUSI):
                                files.append((v.name, os.stat(v.path)))
                    except OSError as e:
                        errore(e)
        except OSError as e:
            errore(e)
        albero[rel] = (files, sotto)
        pila.extend(unisci(rel, n) for n in sotto)
    return albero


def contenuto(albero, base):
    """File {relativo: dimensione} e sottocartelle sotto 'base', in minuscolo."""
    files, cartelle = {}, set()
    pila = [(base, "")]
    while pila:
        rel, interno = pila.pop()
        for nome, st in albero[rel][0]:
            files[unisci(interno, nome.casefold())] = st.st_size
        for nome in albero[rel][1]:
            nuovo = unisci(interno, nome.casefold())
            cartelle.add(nuovo)
            pila.append((unisci(rel, nome), nuovo))
    return files, cartelle


class Indice:
    """Fotografia del disco esterno, interrogabile per nome e per contenuto."""

    def __init__(self, radice, annulla, errore):
        self.albero = scansiona(radice, annulla, errore, SISTEMA)
        self.per_nome, self.per_file, self.per_marchio = {}, {}, {}
        self._cache = {}
        for rel, (files, _) in self.albero.items():
            if rel:
                nome_cartella = rel.rsplit("/", 1)[-1].casefold()
                self.per_nome.setdefault(nome_cartella, []).append(rel)
                if trovato := re.search(r"~([0-9a-f]{6})$", nome_cartella):
                    self.per_marchio.setdefault(trovato[1], []).append(rel)
            for nome, st in files:
                self.per_file.setdefault((nome.casefold(), st.st_size), []).append(rel)

    def contenuto(self, rel):
        if rel not in self._cache:
            self._cache[rel] = contenuto(self.albero, rel)
        return self._cache[rel]

    def simili_per_contenuto(self, files_pc):
        """Cartelle che contengono gli stessi file nelle stesse posizioni."""
        voti = Counter()
        for interno, misura in list(files_pc.items())[:3000]:
            *dirs, nome = interno.split("/")
            posizioni = self.per_file.get((nome, misura), [])
            if len(posizioni) > 50:   # file troppo comune: non discrimina
                continue
            for rel in posizioni:
                parti = rel.split("/") if rel else []
                taglio = len(parti) - len(dirs)
                if taglio >= 0 and [p.casefold() for p in parti[taglio:]] == dirs:
                    base = "/".join(parti[:taglio])
                    if base:
                        voti[base] += 1
        return [b for b, n in voti.most_common(20) if n >= 3]


# ---------------------------------------------------------------- abbinamento

def leggi_mappa(radice, destinazione):
    file_mappa = os.path.join(destinazione, MAPPA)
    if not os.path.exists(file_mappa):
        return {}
    # Una mappa illeggibile deve fermare il backup, non sparire in silenzio.
    with open(file_mappa, encoding="utf-8") as f:
        dati = json.load(f)
    if dati.get("versione") == 2:
        return dati["cartelle"]
    return {k: relativo(radice, os.path.join(destinazione, v))   # formato v1
            for k, v in dati.items()}


def salva_mappa(destinazione, mappa):
    with open(os.path.join(destinazione, MAPPA), "w", encoding="utf-8") as f:
        json.dump({"versione": 2, "cartelle": mappa}, f, ensure_ascii=False, indent=2)


class Abbinatore:
    """Decide in quale cartella del disco finisce ogni cartella del PC."""

    def __init__(self, sorgenti, radice, destinazione, indice, pc, mappa, scelte, chiedi):
        self.sorgenti, self.radice, self.indice = sorgenti, radice, indice
        self.pc, self.mappa, self.scelte, self.chiedi = pc, mappa, scelte, chiedi
        self.base = relativo(radice, destinazione)
        self.bersaglio = {}           # (sorgente, rel) -> rel sul disco
        self.occupate = set()
        self.rifiutate = {}           # (sorgente, rel) -> cartelle scartate
        self.cartelle_pc = {chiave(reale(s, r)) for s in pc for r in pc[s]}
        self.esistenti = {r.casefold(): r for r in indice.albero}

    def risolvi(self):
        presenti = [s for s in self.sorgenti if s in self.pc]
        for s in presenti:            # prima le cartelle scelte
            self._assegna(s, "")
        resto = [(s, r) for s in presenti for r in self.pc[s] if r]
        for s, r in sorted(resto, key=lambda x: (x[1].count("/"), x[1].casefold())):
            self._assegna(s, r)       # poi le sottocartelle, per livello
        return self.bersaglio

    def _libera(self, nome):
        candidato, n = nome, 2
        while candidato.casefold() in self.occupate or candidato.casefold() in self.esistenti:
            candidato, n = f"{nome} ({n})", n + 1
        return candidato

    def _di_altra_cartella(self, disco, percorso_pc):
        """Vero se 'disco' è già la copia naturale di un'altra cartella del PC."""
        d = disco.casefold()
        for s in self.pc:
            t = self.bersaglio.get((s, ""))
            if t and d.startswith(t.casefold() + "/"):
                altra = chiave(reale(s, disco[len(t) + 1:]))
                if altra != chiave(percorso_pc) and altra in self.cartelle_pc:
                    return True
        return False

    def _candidati(self, sorgente, rel, rifiutate):
        percorso = reale(sorgente, rel)
        nomi_pc = componenti(percorso)
        nome = nomi_pc[-1] if nomi_pc else ""
        files_pc, dirs_pc = contenuto(self.pc[sorgente], rel)
        possibili = set(self.indice.per_nome.get(nome, []))
        possibili.update(self.indice.per_marchio.get(marchio(nome), []))
        possibili.update(self.indice.simili_per_contenuto(files_pc))
        risultato = []
        for d in possibili:
            basso = d.casefold()
            if basso in self.occupate or self._di_altra_cartella(d, percorso):
                continue
            if any(basso == x or basso.startswith(x + "/") for x in rifiutate):
                continue
            files_hd, dirs_hd = self.indice.contenuto(d)
            comuni = files_pc.keys() & files_hd.keys()
            identici = sum(files_pc[k] == files_hd[k] for k in comuni)
            sotto = len(dirs_pc & dirs_hd)
            parti = [p.casefold() for p in d.split("/")]
            genitori = 0
            for a, b in zip(reversed(nomi_pc[:-1]), reversed(parti[:-1])):
                if a != b:
                    break
                genitori += 1
            stesso_nome = parti[-1] == nome or parti[-1].endswith("~" + marchio(nome))
            minimo = max(1, min(len(files_pc), len(files_hd)))
            if stesso_nome:
                valido = not rel or comuni or sotto or genitori
            else:
                valido = identici >= 3 and identici / minimo >= 0.5
            if not valido:
                continue
            punti = (0.5 * len(comuni) / minimo
                     + 0.2 * sotto / max(1, min(len(dirs_pc), len(dirs_hd)))
                     + 0.15 * min(genitori, 2) / 2
                     + 0.15 * stesso_nome)
            risultato.append({"rel": d, "punti": round(100 * punti), "file": len(comuni),
                              "sotto": sotto, "genitori": genitori})
        risultato.sort(key=lambda c: (-c["punti"], c["rel"].casefold()))
        return risultato[:30]

    def _assegna(self, sorgente, rel):
        percorso = reale(sorgente, rel)
        k = chiave(percorso)
        rifiutate = set()
        if rel:
            padre, _, nome = rel.rpartition("/")
            rifiutate = self.rifiutate.get((sorgente, padre), set())
            naturale = unisci(self.bersaglio[(sorgente, padre)], nome)
        else:
            nome = os.path.basename(os.path.abspath(sorgente)) or "Unita_" + (
                os.path.splitdrive(sorgente)[0].rstrip(":") or "radice")
            naturale = unisci(self.base, nome)
        self.rifiutate[(sorgente, rel)] = rifiutate
        if naturale.casefold() not in self.esistenti:     # forse già accorciata
            sopra = naturale.rpartition("/")[0]
            if sopra.casefold() in self.esistenti:
                sopra = self.esistenti[sopra.casefold()]
                trovata = equivalente(self.indice.albero[sopra][1], nome, False)
                if trovata:
                    naturale = unisci(sopra, trovata)

        def fissa(destinazione):
            self.bersaglio[(sorgente, rel)] = destinazione
            self.occupate.add(destinazione.casefold())

        # 1. decisione presa in questa sessione (anche se la cartella non esiste ancora)
        if k in self.scelte and self.scelte[k].casefold() not in self.occupate:
            return fissa(self.scelte[k])
        # 2. abbinamento salvato, valido solo se la cartella esiste ancora
        salvata = self.mappa.get(k)
        if salvata and salvata.casefold() in self.esistenti \
                and salvata.casefold() not in self.occupate:
            return fissa(self.esistenti[salvata.casefold()])
        # 3. sottocartella già al posto giusto
        basso = naturale.casefold()
        presente = basso in self.esistenti and basso not in self.occupate
        if rel and presente:
            return fissa(self.esistenti[basso])
        # 4. ricerca di una gemella altrove sul disco
        candidati = self._candidati(sorgente, rel, rifiutate)
        if candidati:
            unico = len(candidati) == 1 and candidati[0]["rel"].casefold() == basso
            if unico and candidati[0]["file"]:
                return fissa(candidati[0]["rel"])
            nuova = self._libera(naturale)
            scelta = self.chiedi(percorso, candidati, nuova)
            if scelta is None:
                scelta = nuova
                self.rifiutate[(sorgente, rel)] = rifiutate | {
                    c["rel"].casefold() for c in candidati}
            self.scelte[k] = scelta
            return fissa(scelta)
        if presente:                  # omonima senza indizi, es. vuota
            return fissa(self.esistenti[basso])
        fissa(self._libera(naturale))


def analizza(sorgenti, radice, destinazione, ignora_ora, scelte, annulla, avvisa, chiedi, stato):
    conta = {"nuovo": 0, "aggiornato": 0, "uguale": 0,
             "disco_piu_recente": 0, "anomalo": 0, "errori": 0}

    def errore(e):
        conta["errori"] += 1
        avvisa(f"ERRORE lettura: {e}")

    mappa = leggi_mappa(radice, destinazione)
    pc = {}
    for s in sorgenti:
        if not os.path.isdir(s):
            errore(f"cartella non trovata: {s}")
            continue
        stato(f"Lettura PC: {s}")
        pc[s] = scansiona(s, annulla, errore)
    stato("Lettura disco esterno (può richiedere minuti)...")
    indice = Indice(radice, annulla, errore)
    stato("Ricerca cartelle gemelle...")
    bersaglio = Abbinatore(sorgenti, radice, destinazione, indice, pc, mappa,
                           scelte, chiedi).risolvi()

    # Nomi sul disco: riusa quelli esistenti, accorcia i nuovi troppo lunghi.
    presenti = {r.casefold(): r for r in indice.albero}
    esistenti = set(presenti)
    for r, (files, _) in indice.albero.items():
        esistenti.update(unisci(r, n).casefold() for n, _ in files)
    corto = Accorciatore(radice, esistenti)
    logici = {}                       # (sorgente, rel) -> [(nome, stat, logico)]
    for (s, rel), d in bersaglio.items():
        if annulla.is_set():
            raise Annullato
        sul_disco = ([n for n, _ in indice.albero[presenti[d.casefold()]][0]]
                     if d.casefold() in presenti else [])
        corto.adatta(d, False)
        logici[(s, rel)] = []
        for nome, st in pc[s][rel][0]:
            logico = unisci(d, equivalente(sul_disco, nome, True) or nome)
            corto.adatta(logico, True)
            logici[(s, rel)].append((nome, st, logico))
    for nodo in corto.nodi.values():
        if nodo["nome"] != nodo["originale"]:
            avvisa(f"ACCORCIATO: {nodo['originale']} → {nodo['nome']}")

    piano, cartelle, usati = [], [], set()
    extra = 0                         # spazio netto richiesto
    for (s, rel), d in bersaglio.items():
        if annulla.is_set():
            raise Annullato
        percorso, fisica = reale(s, rel), corto.fisico(d)
        arrivo = reale(radice, fisica)
        if d.casefold() not in presenti:
            cartelle.append(arrivo)
            if corto.eccesso(d, False) > 0:
                avvisa(f"OLTRE IL LIMITE (impossibile accorciare, copio comunque): {arrivo}")
        padre, _, nome_cartella = rel.rpartition("/")
        if not rel or fisica.casefold() != unisci(
                corto.fisico(bersaglio[(s, padre)]), nome_cartella).casefold():
            mappa[chiave(percorso)] = fisica
            avvisa(f"ABBINATA: {percorso} → {arrivo}")
        for nome, st, logico in logici[(s, rel)]:
            src = os.path.join(percorso, nome)
            dst = reale(radice, corto.fisico(logico))
            if logico.casefold() not in esistenti and corto.eccesso(logico, True) > 0:
                avvisa(f"OLTRE IL LIMITE (impossibile accorciare, copio comunque): {dst}")
            if dst.casefold() in usati:
                errore(f"due file del PC puntano a {dst}: salto {src}")
                continue
            usati.add(dst.casefold())
            try:
                azione, gia = decidi(st, lungo(dst), ignora_ora)
            except OSError as e:
                errore(e)
                continue
            conta[azione] += 1
            if azione in ("nuovo", "aggiornato"):
                piano.append((src, dst, st.st_size, azione))
                extra += st.st_size - gia
            elif azione == "disco_piu_recente":
                avvisa(f"SALTATO (disco più recente): {src}")
            elif azione == "anomalo":
                avvisa(f"ATTENZIONE (stessa data, dimensione diversa, non copiato): {src}")
    return piano, cartelle, conta, extra, mappa


# ---------------------------------------------------------------- copia

def decidi(st_pc, percorso_disco, ignora_ora):
    """Restituisce (azione, byte_già_presenti)."""
    try:
        st_hd = os.stat(percorso_disco)
    except FileNotFoundError:
        return "nuovo", 0
    delta = st_pc.st_mtime - st_hd.st_mtime
    stessa_misura = st_pc.st_size == st_hd.st_size
    if ignora_ora and stessa_misura and abs(abs(delta) - 3600) <= TOLLERANZA:
        return "uguale", st_hd.st_size
    if delta > TOLLERANZA:
        return "aggiornato", st_hd.st_size
    if delta < -TOLLERANZA:
        return "disco_piu_recente", st_hd.st_size
    return ("uguale" if stessa_misura else "anomalo"), st_hd.st_size


def rimuovi(percorso):
    try:
        os.chmod(percorso, os.stat(percorso).st_mode | stat.S_IWRITE)
        os.remove(percorso)
    except OSError:
        pass


def copia(src, dst, annulla, avanzamento):
    """Copia su file temporaneo, poi sostituisce: mai file troncati."""
    src, dst = lungo(src), lungo(dst)
    os.makedirs(os.path.dirname(dst), exist_ok=True)
    fd, tmp = tempfile.mkstemp(prefix=".bk_", suffix=".tmp", dir=os.path.dirname(dst))
    try:
        with os.fdopen(fd, "wb") as uscita, open(src, "rb") as entrata:
            prima = os.fstat(entrata.fileno())
            while True:
                if annulla.is_set():
                    raise Annullato
                blocco = entrata.read(BLOCCO)
                if not blocco:
                    break
                uscita.write(blocco)
                avanzamento(len(blocco))
            uscita.flush()
            os.fsync(uscita.fileno())
        dopo = os.stat(src)
        if (dopo.st_size, dopo.st_mtime_ns) != (prima.st_size, prima.st_mtime_ns):
            raise OSError(f"file modificato durante la copia: {src}")
        if os.path.getsize(tmp) != dopo.st_size:
            raise OSError(f"copia incompleta: {src}")
        shutil.copystat(src, tmp)     # conserva la data di modifica
        if os.path.exists(dst):       # la sola lettura blocca la sostituzione
            os.chmod(dst, os.stat(dst).st_mode | stat.S_IWRITE)
        os.replace(tmp, dst)
    finally:
        if os.path.exists(tmp):
            rimuovi(tmp)


def umano(n):
    segno, n = ("-" if n < 0 else ""), abs(n)
    for unita in ("B", "KB", "MB", "GB"):
        if n < 1024:
            return f"{segno}{n:.1f} {unita}"
        n /= 1024
    return f"{segno}{n:.1f} TB"


def esegui(sorgenti, radice, destinazione, ignora_ora, solo_anteprima, scelte,
           annulla, invia, chiedi):
    righe = []

    def avvisa(testo):
        righe.append(testo)
        invia("log", testo)

    inizio = time.time()
    try:
        piano, cartelle, conta, extra, mappa = analizza(
            sorgenti, radice, destinazione, ignora_ora, scelte, annulla, avvisa,
            chiedi, lambda t: invia("stato", t))
        totale = sum(p[2] for p in piano)
        avvisa(f"Nuovi: {conta['nuovo']} | Aggiornati: {conta['aggiornato']} | "
               f"Invariati: {conta['uguale']} | Disco più recente: "
               f"{conta['disco_piu_recente']} | Anomalie: {conta['anomalo']}")
        avvisa(f"Da copiare: {len(piano)} file, {umano(totale)} | "
               f"Cartelle da creare: {len(cartelle)}")

        if solo_anteprima:
            for c in cartelle:
                avvisa(f"[cartella nuova] {c}")
            for src, dst, byte, azione in piano:
                avvisa(f"[{azione}] {src} → {dst} ({umano(byte)})")
            invia("fine", f"Anteprima completata. Nessun file copiato. "
                          f"Errori: {conta['errori']}")
            return

        libero = shutil.disk_usage(destinazione).free
        if extra > libero:
            invia("fine", f"STOP: spazio insufficiente. Servono {umano(extra)}, "
                          f"liberi {umano(libero)}.")
            return

        salva_mappa(destinazione, mappa)
        for c in cartelle:            # include le sottocartelle vuote
            try:
                os.makedirs(lungo(c), exist_ok=True)
            except OSError as e:
                conta["errori"] += 1
                avvisa(f"ERRORE cartella: {e}")
        fatti = copiati = 0
        ultimo = 0.0

        def avanzamento(n):
            nonlocal fatti, ultimo
            fatti += n
            if time.time() - ultimo > 0.1:
                ultimo = time.time()
                invia("progresso", 100 * fatti / max(totale, 1))

        for i, (src, dst, _, azione) in enumerate(piano, 1):
            if annulla.is_set():
                raise Annullato
            if not os.path.isdir(destinazione):
                raise OSError("disco esterno scollegato")
            invia("stato", f"{i}/{len(piano)}: {os.path.basename(src)}")
            try:
                copia(src, dst, annulla, avanzamento)
                copiati += 1
                avvisa(f"COPIATO [{azione}]: {src} → {dst}")
            except OSError as e:
                conta["errori"] += 1
                avvisa(f"ERRORE copia: {e}")

        invia("progresso", 100)
        esito = (f"Backup finito in {time.time() - inizio:.0f} s. "
                 f"Copiati: {copiati}. Errori: {conta['errori']}.")
        avvisa(esito)
        invia("fine", esito)
    except Annullato:
        avvisa("Operazione annullata.")
        invia("fine", "Annullato. I file già copiati restano validi.")
    except Exception as e:
        avvisa(f"ERRORE: {e}")
        invia("fine", f"Interrotto: {e}")
    finally:
        if not solo_anteprima and os.path.isdir(destinazione) and righe:
            try:
                cartella = os.path.join(destinazione, "_log_backup")
                os.makedirs(cartella, exist_ok=True)
                nome = datetime.now().strftime("backup_%Y%m%d_%H%M%S.txt")
                with open(os.path.join(cartella, nome), "w", encoding="utf-8",
                          errors="replace") as f:
                    f.write("\n".join(righe))
            except OSError as e:
                invia("log", f"Log non salvato: {e}")
        invia("chiuso", None)


# ---------------------------------------------------------------- interfaccia

# Palette e componenti: stessa grafica di "Revisore Norme" (tema scuro).
BG = "#09090B"
PANEL = "#121215"
PANEL2 = "#1A1A1F"
BORDER = "#2B2B32"
ACCENT = "#7A1018"
ACCENT_HI = "#9E1A25"
ACCENT_LO = "#4A0A0F"
TITLE = "#E2474F"
TEXT = "#E06A6A"
MUTED = "#A87474"
SOFT = "#DDB4B4"
ON_ACCENT = "#F6E3E3"
UI_FONT = "Segoe UI"
SERIF = "Georgia"
MONO = "Consolas"


def applica_tema(root):
    root.configure(bg=BG)
    st = ttk.Style(root)
    st.theme_use("clam")
    st.configure(".", background=BG, foreground=TEXT, fieldbackground=PANEL2, bordercolor=BORDER,
                 lightcolor=PANEL2, darkcolor=PANEL2, troughcolor=PANEL2, focuscolor=ACCENT,
                 selectbackground=ACCENT, selectforeground=ON_ACCENT, font=(UI_FONT, 10))
    st.configure("TFrame", background=BG)
    st.configure("Card.TFrame", background=PANEL)
    st.configure("TLabel", background=BG, foreground=TEXT)
    st.configure("Card.TLabel", background=PANEL, foreground=TEXT)
    st.configure("Muted.TLabel", background=PANEL, foreground=MUTED, font=(UI_FONT, 9))
    st.configure("CardTitle.TLabel", background=PANEL, foreground=TITLE, font=(UI_FONT, 10, "bold"))
    st.configure("Title.TLabel", background=BG, foreground=TITLE, font=(SERIF, 24, "bold"))
    st.configure("Sub.TLabel", background=BG, foreground=MUTED, font=(UI_FONT, 10))
    st.configure("Tag.TLabel", background=ACCENT_LO, foreground=TEXT, font=(UI_FONT, 8, "bold"),
                 padding=(8, 2))
    st.configure("TCheckbutton", background=PANEL, foreground=TEXT, indicatorbackground=PANEL2,
                 indicatorforeground=TITLE, indicatorcolor=PANEL2, upperbordercolor=BORDER,
                 lowerbordercolor=BORDER, focuscolor=PANEL)
    st.map("TCheckbutton", background=[("active", PANEL)],
           foreground=[("disabled", "#5E4444"), ("active", TITLE)],
           indicatorcolor=[("selected", ACCENT), ("pressed", ACCENT_HI)])
    st.configure("TButton", background=PANEL2, foreground=TEXT, bordercolor=BORDER,
                 focusthickness=0, padding=(12, 6), relief="flat")
    st.map("TButton", background=[("pressed", ACCENT_LO), ("active", "#24242B")],
           foreground=[("active", TITLE), ("disabled", "#5E4444")],
           bordercolor=[("active", ACCENT)])
    st.configure("Accent.TButton", background=ACCENT, foreground=ON_ACCENT, bordercolor=ACCENT,
                 font=(UI_FONT, 12, "bold"), padding=(16, 12))
    st.map("Accent.TButton",
           background=[("disabled", "#2A1416"), ("pressed", ACCENT_LO), ("active", ACCENT_HI)],
           foreground=[("disabled", "#6E4A4A"), ("active", ON_ACCENT)],
           bordercolor=[("active", ACCENT_HI)])
    st.configure("TEntry", fieldbackground=PANEL2, foreground=TEXT, insertcolor=TITLE,
                 bordercolor=BORDER, padding=4)
    st.map("TEntry", bordercolor=[("focus", ACCENT)], fieldbackground=[("readonly", PANEL2)],
           foreground=[("readonly", TEXT)])
    st.configure("Horizontal.TProgressbar", troughcolor=PANEL2, background=ACCENT,
                 bordercolor=BORDER, lightcolor=ACCENT_HI, darkcolor=ACCENT)
    st.configure("Vertical.TScrollbar", background=PANEL2, troughcolor=PANEL, bordercolor=PANEL,
                 arrowcolor=MUTED, lightcolor=PANEL2, darkcolor=PANEL2)
    st.map("Vertical.TScrollbar", background=[("active", ACCENT)])
    st.configure("Treeview", background=PANEL2, fieldbackground=PANEL2, foreground=TEXT,
                 bordercolor=BORDER, rowheight=26)
    st.map("Treeview", background=[("selected", ACCENT)], foreground=[("selected", ON_ACCENT)])
    st.configure("Treeview.Heading", background=PANEL, foreground=TITLE, relief="flat",
                 font=(UI_FONT, 9, "bold"), padding=(6, 6))
    st.map("Treeview.Heading", background=[("active", PANEL2)])
    return st


def scheda(parent, titolo=None, **pack):
    esterno = tk.Frame(parent, bg=PANEL, highlightthickness=1, highlightbackground=BORDER,
                       highlightcolor=BORDER)
    esterno.pack(**pack)
    tk.Frame(esterno, bg=ACCENT, width=3).pack(side="left", fill="y")
    interno = ttk.Frame(esterno, style="Card.TFrame", padding=(14, 10, 14, 12))
    interno.pack(side="left", fill="both", expand=True)
    if titolo:
        ttk.Label(interno, text=titolo.upper(), style="CardTitle.TLabel").pack(
            anchor="w", pady=(0, 8))
    return interno


class Scelta(tk.Toplevel):
    """Finestra: quale cartella del disco corrisponde a questa del PC?"""

    def __init__(self, master, percorso, candidati, nuova, rispondi, annulla):
        super().__init__(master)
        self.configure(bg=BG)
        self.title("Cartella già presente sul disco?")
        self.geometry("920x440")
        self.minsize(720, 360)
        self.transient(master)
        radice = master.radice.get()

        testa = ttk.Frame(self, padding=(18, 14, 18, 6))
        testa.pack(fill="x")
        ttk.Label(testa, text="Cartella gemella?", style="Title.TLabel",
                  font=(SERIF, 18, "bold")).pack(anchor="w")
        ttk.Label(testa, style="Sub.TLabel", wraplength=860, justify="left",
                  text=f"Cartella del PC: {percorso}\nSe non scegli nulla, "
                       f"viene creata: {reale(radice, nuova)}").pack(anchor="w", pady=(4, 0))

        barra = ttk.Frame(self, padding=(18, 8, 18, 16))
        barra.pack(side="bottom", fill="x")

        corpo = scheda(self, None, padx=18, pady=6, fill="both", expand=True)
        colonne = ("punti", "file", "sotto", "genitori")
        albero = ttk.Treeview(corpo, columns=colonne, selectmode="browse", height=6)
        albero.heading("#0", text="Cartella sul disco", anchor="w")
        albero.column("#0", width=380)
        for c, testo in zip(colonne, ("Affinità %", "File comuni", "Sottocartelle",
                                      "Parent uguali")):
            albero.heading(c, text=testo)
            albero.column(c, width=96, anchor="center", stretch=False)
        for i, c in enumerate(candidati):
            albero.insert("", "end", iid=str(i), text=reale(radice, c["rel"]),
                          values=[c[k] for k in colonne])
        albero.selection_set("0")
        albero.pack(fill="both", expand=True)

        def chiudi(valore):
            self.destroy()
            rispondi.put(valore)

        def usa():
            if albero.selection():
                chiudi(candidati[int(albero.selection()[0])]["rel"])

        def stop():
            annulla.set()
            self.destroy()

        ttk.Button(barra, text="Usa la cartella selezionata", style="Accent.TButton",
                   command=usa).pack(side="left")
        ttk.Button(barra, text="Crea nuova", command=lambda: chiudi(None)).pack(
            side="left", padx=10)
        ttk.Button(barra, text="Annulla backup", command=stop).pack(side="right")
        self.protocol("WM_DELETE_WINDOW", stop)
        self.after(50, self._cattura)

    def _cattura(self):
        try:
            self.grab_set()
        except tk.TclError:
            self.after(50, self._cattura)


class App(tk.Tk):
    def __init__(self):
        super().__init__()
        self.title("Backup PC → Disco esterno")
        self.geometry("1120x800")
        self.minsize(940, 720)
        try:
            from ctypes import windll
            windll.shcore.SetProcessDpiAwareness(1)
        except Exception:
            pass
        applica_tema(self)
        try:                          # icona della finestra (anche nell'exe)
            self.iconbitmap(default=os.path.join(getattr(sys, "_MEIPASS", AQUI),
                                                 "backup_icona.ico"))
        except Exception:
            pass
        self.coda = queue.Queue()
        self.annulla = threading.Event()
        self.lavoro = None
        self.scelte = {}              # decisioni della sessione
        self.destinazione = tk.StringVar()
        self.radice = tk.StringVar()
        self.ignora_ora = tk.BooleanVar(value=False)
        self.stato = tk.StringVar(value="Pronto.")
        self._costruisci()
        self._carica()
        self.protocol("WM_DELETE_WINDOW", self._chiudi)
        self.after(100, self._leggi_coda)

    def _costruisci(self):
        self.bottoni = []

        def bottone(padre, testo, comando, stile="TButton"):
            b = ttk.Button(padre, text=testo, command=comando, style=stile)
            self.bottoni.append(b)
            return b

        # intestazione
        testa = ttk.Frame(self, padding=(24, 18, 24, 8))
        testa.pack(fill="x")
        sinistra = ttk.Frame(testa)
        sinistra.pack(side="left")
        ttk.Label(sinistra, text="Backup PC", style="Title.TLabel").pack(anchor="w")
        ttk.Label(sinistra, text="Designed by R.M. Polidoro",
                  style="Sub.TLabel").pack(anchor="w")
        ttk.Label(testa, text="INCREMENTALE", style="Tag.TLabel").pack(side="right", anchor="n")
        tk.Frame(self, bg=ACCENT, height=2).pack(fill="x", padx=24)

        # piè di pagina
        piede = ttk.Frame(self, padding=(24, 12, 24, 18))
        piede.pack(side="bottom", fill="x")
        ttk.Label(piede, textvariable=self.stato, style="Sub.TLabel").pack(anchor="w")
        self.progresso = ttk.Progressbar(piede, maximum=100)
        self.progresso.pack(fill="x", pady=(4, 10))
        azioni = ttk.Frame(piede)
        azioni.pack(fill="x")
        self.b_go = bottone(azioni, "AVVIA BACKUP", lambda: self._avvia(False), "Accent.TButton")
        self.b_go.pack(side="left", fill="x", expand=True)
        bottone(azioni, "Anteprima", lambda: self._avvia(True)).pack(side="left", padx=(10, 0),
                                                                    ipady=8)
        self.b_stop = ttk.Button(azioni, text="Annulla", command=self.annulla.set,
                                 state="disabled")
        self.b_stop.pack(side="left", padx=(10, 0), ipady=8)

        corpo = ttk.Frame(self, padding=(24, 12, 24, 0))
        corpo.pack(fill="both", expand=True)
        col_s = ttk.Frame(corpo)
        col_s.pack(side="left", fill="both", expand=False)
        col_d = ttk.Frame(corpo)
        col_d.pack(side="left", fill="both", expand=True, padx=(16, 0))

        # 1. cartelle del PC
        c1 = scheda(col_s, "1 · Cartelle del PC (sottocartelle incluse)", fill="x")
        riquadro = tk.Frame(c1, bg=PANEL)
        riquadro.pack(fill="x")
        self.lista = tk.Listbox(riquadro, height=3, bg=PANEL2, fg=TEXT, selectbackground=ACCENT,
                                selectforeground=ON_ACCENT, highlightthickness=1,
                                highlightbackground=BORDER, highlightcolor=ACCENT, bd=0,
                                activestyle="none", font=(UI_FONT, 9), width=58,
                                selectmode="extended")
        self.lista.pack(side="left", fill="x", expand=True)
        barra = ttk.Frame(c1, style="Card.TFrame")
        barra.pack(fill="x", pady=(8, 0))
        bottone(barra, "＋  Aggiungi cartella", self._aggiungi).pack(side="left")
        bottone(barra, "Rimuovi", self._togli).pack(side="left", padx=8)

        # 2-3. disco esterno
        for n, titolo, nota, variabile, comando in (
                ("2", "Destinazione sul disco esterno",
                 "Qui nascono le cartelle che non esistono ancora sul disco.",
                 self.destinazione, self._scegli),
                ("3", "Zona di ricerca delle cartelle esistenti",
                 "Di norma la radice del disco: evita doppioni se hai spostato cartelle.",
                 self.radice, self._scegli_radice)):
            c = scheda(col_s, f"{n} · {titolo}", fill="x", pady=(12, 0))
            riga = ttk.Frame(c, style="Card.TFrame")
            riga.pack(fill="x")
            ttk.Entry(riga, textvariable=variabile, state="readonly").pack(
                side="left", fill="x", expand=True)
            bottone(riga, "Sfoglia", comando).pack(side="left", padx=(6, 0))
            ttk.Label(c, text=nota, style="Muted.TLabel").pack(anchor="w", pady=(6, 0))

        # 4. opzioni
        c4 = scheda(col_s, "4 · Opzioni", fill="x", pady=(12, 0))
        riga = ttk.Frame(c4, style="Card.TFrame")
        riga.pack(fill="x")
        ttk.Checkbutton(riga, variable=self.ignora_ora,
                        text="Disco FAT32: ignora scarto di 1 ora").pack(side="left")
        bottone(riga, "Dimentica abbinamenti", self._dimentica).pack(side="right")

        # registro
        cr = scheda(col_d, "Registro", fill="both", expand=True)
        tf = tk.Frame(cr, bg=PANEL)
        tf.pack(fill="both", expand=True)
        self.log = tk.Text(tf, bg="#0E0E11", fg=SOFT, insertbackground=TITLE,
                           selectbackground=ACCENT, bd=0, highlightthickness=1,
                           highlightbackground=BORDER, font=(MONO, 9), wrap="word",
                           padx=10, pady=8)
        scorri = ttk.Scrollbar(tf, orient="vertical", command=self.log.yview)
        self.log.configure(yscrollcommand=scorri.set)
        self.log.pack(side="left", fill="both", expand=True)
        scorri.pack(side="right", fill="y")
        self.log.tag_configure("h", foreground=TITLE, font=(MONO, 9, "bold"))
        self.log.tag_configure("err", foreground="#FF7B7B")
        self.log.insert("end", "Pronto.\n1. Aggiungi le cartelle   2. Scegli la destinazione   "
                               "3. Anteprima o Avvia\n", "h")
        self.log.configure(state="disabled")

    def _sorgenti(self):
        return list(self.lista.get(0, "end"))

    @staticmethod
    def _radice_di(destinazione):
        """Su Windows l'unità (es. E:\\); altrove la cartella stessa."""
        return Path(destinazione).anchor if os.name == "nt" else destinazione

    def _carica(self):
        try:
            dati = json.loads(CONFIG.read_text(encoding="utf-8"))
        except (OSError, ValueError):
            return
        for s in dati.get("sorgenti", []):
            self.lista.insert("end", s)
        dst = dati.get("destinazione", "")
        self.destinazione.set(dst)
        self.radice.set(dati.get("radice") or (self._radice_di(dst) if dst else ""))
        self.ignora_ora.set(dati.get("ignora_ora", False))

    def _salva(self):
        dati = {"sorgenti": self._sorgenti(), "destinazione": self.destinazione.get(),
                "radice": self.radice.get(), "ignora_ora": self.ignora_ora.get()}
        try:
            CONFIG.write_text(json.dumps(dati, ensure_ascii=False, indent=2),
                              encoding="utf-8")
        except OSError:
            pass

    def _cambiato(self):
        self.scelte.clear()
        self._salva()

    def _aggiungi(self):
        scelta = filedialog.askdirectory(title="Cartella da salvare", mustexist=True)
        if not scelta:
            return
        scelta = os.path.normpath(scelta)
        for s in self._sorgenti():
            if contiene(s, scelta) or contiene(scelta, s):
                messagebox.showwarning("Sovrapposizione", f"Si sovrappone a:\n{s}")
                return
        self.lista.insert("end", scelta)
        self._cambiato()

    def _togli(self):
        for i in reversed(self.lista.curselection()):
            self.lista.delete(i)
        self._cambiato()

    def _scegli(self):
        scelta = filedialog.askdirectory(title="Cartella sul disco esterno", mustexist=True)
        if scelta:
            scelta = os.path.normpath(scelta)
            self.destinazione.set(scelta)
            self.radice.set(self._radice_di(scelta))
            self._cambiato()

    def _scegli_radice(self):
        scelta = filedialog.askdirectory(title="Dove cercare", mustexist=True)
        if scelta:
            self.radice.set(os.path.normpath(scelta))
            self._cambiato()

    def _dimentica(self):
        if not messagebox.askyesno("Dimentica", "Azzerare gli abbinamenti salvati? "
                                   "Nessun file viene cancellato."):
            return
        self.scelte.clear()
        try:
            os.remove(os.path.join(self.destinazione.get(), MAPPA))
        except FileNotFoundError:
            pass
        except OSError as e:
            return messagebox.showerror("Errore", str(e))
        self.stato.set("Abbinamenti azzerati.")

    def _blocca(self, occupato):
        for b in self.bottoni:
            b.configure(state="disabled" if occupato else "normal")
        self.b_go.configure(text="COPIA IN CORSO…" if occupato else "AVVIA BACKUP")
        self.b_stop.configure(state="normal" if occupato else "disabled")

    def _avvia(self, anteprima):
        sorgenti, dst, radice = self._sorgenti(), self.destinazione.get(), self.radice.get()
        if not sorgenti:
            return messagebox.showerror("Manca", "Aggiungi almeno una cartella.")
        if not dst or not os.path.isdir(dst) or not os.path.isdir(radice):
            return messagebox.showerror(
                "Disco", "Destinazione non trovata. Collega il disco o scegli di nuovo.")
        if not contiene(radice, dst):
            return messagebox.showerror(
                "Percorsi", "La destinazione (2) deve stare dentro la zona di ricerca (3).")
        if any(contiene(s, radice) or contiene(radice, s) for s in sorgenti):
            return messagebox.showerror(
                "Percorsi", "Una cartella del PC si sovrappone alla zona di ricerca (3).")
        self._salva()
        self.log.configure(state="normal")
        self.log.delete("1.0", "end")
        self.log.configure(state="disabled")
        self.progresso["value"] = 0
        self.annulla.clear()
        self._blocca(True)

        def chiedi(percorso, candidati, nuova):
            risposta = queue.Queue()
            self.coda.put(("chiedi", (percorso, candidati, nuova, risposta)))
            while not self.annulla.is_set():
                try:
                    return risposta.get(timeout=0.2)
                except queue.Empty:
                    pass
            raise Annullato

        self.lavoro = threading.Thread(
            target=esegui,
            args=(sorgenti, radice, dst, self.ignora_ora.get(), anteprima, self.scelte,
                  self.annulla, lambda tipo, val: self.coda.put((tipo, val)), chiedi),
            daemon=True)
        self.lavoro.start()

    @staticmethod
    def _tag(riga):
        if riga.startswith(("ERRORE", "OLTRE", "ATTENZIONE")):
            return "err"
        if riga.startswith(("Nuovi:", "Da copiare:", "Backup finito", "Operazione")):
            return "h"
        return None

    def _leggi_coda(self):
        testi = []
        try:
            for _ in range(500):      # limite: l'interfaccia resta reattiva
                tipo, val = self.coda.get_nowait()
                if tipo == "log":
                    testi.append(val)
                elif tipo in ("stato", "fine"):
                    self.stato.set(val)
                elif tipo == "progresso":
                    self.progresso["value"] = val
                elif tipo == "chiedi":
                    Scelta(self, *val, self.annulla)
                elif tipo == "chiuso":
                    for w in self.winfo_children():
                        if isinstance(w, Scelta):
                            w.destroy()
                    self._blocca(False)
        except queue.Empty:
            pass
        if testi:
            self.log.configure(state="normal")
            for riga in testi:
                riga = riga.encode("utf-8", "replace").decode("utf-8")
                self.log.insert("end", riga + "\n", self._tag(riga))
            self.log.see("end")
            self.log.configure(state="disabled")
        self.after(100, self._leggi_coda)

    def _chiudi(self):
        if self.lavoro and self.lavoro.is_alive():
            if not messagebox.askyesno("Backup in corso", "Interrompere e uscire?"):
                return
            self.annulla.set()
            self.lavoro.join(timeout=10)
        self._salva()
        self.destroy()


if __name__ == "__main__":
    App().mainloop()
