# Backup PC

Backup incrementale con interfaccia grafica per Windows. Copia su un disco esterno le cartelle che scegli, trasferisce solo i file nuovi o più recenti di quelli già presenti sul disco, ritrova le cartelle che hai già salvato altrove per evitare doppioni e accorcia i nomi che superano il limite di 260 caratteri di Windows.

Il programma è un solo file Python. Usa soltanto la libreria standard, non si collega a internet e non usa servizi di intelligenza artificiale.

*English summary: a single-file Windows GUI (Python, Tkinter, standard library only) that incrementally backs up chosen folders to an external drive. It copies a file only when the PC version is newer, matches folders that already exist elsewhere on the drive instead of duplicating them, and shortens names that exceed the Windows path limit. It never deletes anything on the drive.*

## Schermate

Le immagini mostrano dati di esempio.

**Anteprima.** Il registro elenca ciò che il programma farebbe, senza copiare nulla.

![Finestra principale dopo l'anteprima](docs/screenshot-principale.png)

**Cartella gemella.** Il programma ha trovato sul disco cartelle simili a quella del PC e chiede quale usare, invece di crearne un doppione.

![Dialogo per scegliere la cartella gemella sul disco](docs/screenshot-cartella-gemella.png)

**Backup completato.** Il registro riporta ogni file copiato e l'esito finale.

![Finestra principale a backup completato](docs/screenshot-backup-completato.png)

## Cosa fa

1. **Copia solo ciò che serve.** Per ogni file confronta data di modifica e dimensione con la copia sul disco. Se il file del PC non è più recente, salta l'operazione e risparmia tempo e letture.
2. **Include tutte le sottocartelle**, comprese quelle vuote.
3. **Evita i doppioni di cartelle.** Prima di creare una cartella sul disco, cerca una cartella corrispondente nella zona che indichi (di solito l'intero disco). Se hai spostato una cartella di backup, il programma la ritrova e continua a lavorare in quella. Non unisce mai cartelle da solo: ti mostra i candidati con un indice di affinità e decidi tu.
4. **Accorcia i nomi troppo lunghi.** Se un percorso supera 259 caratteri o un nome supera 255, taglia la parte finale del nome. Conserva l'estensione e aggiunge un codice breve (per esempio `~a1b2c3`), così due nomi che iniziano allo stesso modo non si sovrascrivono. Ogni taglio compare nel registro.
5. **Copia in modo sicuro.** Scrive su un file temporaneo e lo sostituisce solo a copia completata, quindi un'interruzione non lascia file troncati. Conserva la data di modifica originale e rifiuta di copiare un file che cambia durante la copia.

### Regole di confronto

| Situazione | Azione |
|---|---|
| File assente sul disco | copia |
| File del PC più recente di oltre 2 secondi | sovrascrive la copia sul disco |
| Stessa data e stessa dimensione | salta |
| File del disco più recente | salta e segnala nel registro |
| Stessa data, dimensione diversa | salta e segnala nel registro |

La tolleranza di 2 secondi copre la risoluzione dei dischi FAT32 ed exFAT. Per un disco FAT32 puoi attivare l'opzione che ignora lo scarto di un'ora dovuto al cambio dell'ora legale.

## Requisiti

- Windows 10 o 11
- Python 3 con Tcl/Tk (installazione standard da python.org). La versione di test è la 3.12.

## Uso

1. Scarica `backup_pc.pyw` (e `backup_icona.ico`, se vuoi l'icona nella finestra).
2. Fai doppio clic su `backup_pc.pyw`.
3. **Cartelle del PC**: aggiungi le cartelle da salvare.
4. **Destinazione**: scegli la cartella del disco esterno in cui creare le cartelle nuove.
5. **Zona di ricerca**: di norma coincide con la radice del disco. Qui il programma cerca le cartelle già salvate.
6. Premi **Anteprima**. Il programma elenca tutto ciò che farebbe senza copiare nulla.
7. Premi **Avvia backup**.

Esegui sempre l'anteprima prima del primo backup.

## Eseguibile (.exe)

Nella sezione *Releases* trovi `Backup_PC.exe`, compilato con `crea_exe.bat` da questo sorgente. L'eseguibile non ha firma digitale: SmartScreen può mostrare l'avviso «Windows ha protetto il PC» e alcuni antivirus possono segnalarlo come falso positivo. È un comportamento noto degli eseguibili creati con PyInstaller. Per verificare di avere il file originale, confronta il suo hash con quello scritto nelle note della release:

```
certutil -hashfile Backup_PC.exe SHA256
```

Se preferisci non eseguire un file già compilato, crealo tu: metti `backup_pc.pyw`, `backup_icona.ico` e `crea_exe.bat` nella stessa cartella e avvia `crea_exe.bat`. Lo script installa PyInstaller e crea `dist\Backup PC.exe`. Il programma è un solo file leggibile.

## File che il programma crea

| Posizione | Contenuto |
|---|---|
| `%USERPROFILE%\.backup_pc.json` | cartelle scelte, destinazione e opzioni |
| `<destinazione>\.backup_mappa.json` | abbinamenti tra cartelle del PC e cartelle del disco |
| `<destinazione>\_log_backup\backup_AAAAMMGG_OOMMSS.txt` | registro di ogni backup (non per l'anteprima) |

Il pulsante **Dimentica abbinamenti** azzera la mappa senza toccare alcun file.

## Cosa non fa

- **Non cancella nulla sul disco.** Un file eliminato sul PC resta sul disco. Un file rinominato sul PC genera un nuovo file sul disco accanto al vecchio.
- **Non conserva le versioni.** La copia sul disco riflette l'ultimo stato del PC. Se un file si corrompe sul PC ma conserva una data recente, sovrascrive la copia buona. Per documenti insostituibili affianca un secondo backup con cronologia delle versioni.
- **Confronta data e dimensione, non il contenuto.** Una modifica che lascia invariati entrambi i valori non viene rilevata.
- **Salta collegamenti simbolici e giunzioni**, per evitare cicli.
- **Esclude** `~$*`, `Thumbs.db`, `desktop.ini` e i file temporanei del programma.
- **File OneDrive "solo online":** la lettura può avviarne il download.
- Se la lettera del disco cambia (da `E:` a `F:`), scegli di nuovo la destinazione.
- Un percorso che resta oltre il limite anche con i nomi ridotti al minimo viene copiato comunque, con un avviso nel registro.

## Stato del progetto

Versione iniziale. La logica dispone di test automatici su un file system di prova; il comportamento su Windows reale dipende dalla tua configurazione. Usa l'anteprima e segnala i problemi nella sezione *Issues*, indicando il testo del registro.

## Autore e licenza

Ideato da Riccardo Maria Polidoro. Rilasciato con licenza MIT (vedi `LICENSE`).
