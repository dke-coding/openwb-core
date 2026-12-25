# Arbeitsregeln für diesen Fork

Dieses Repository ist öffentlich. Auch ein Zweig ohne Pull Request ist sofort für alle lesbar, und was
einmal hochgeladen ist, lässt sich nicht sicher zurückholen.

## Vor jedem Hochladen

Vor jedem `git push` und bevor ein Titel, Text oder Kommentar auf GitHub geht, läuft lokal
`oeffentlich_check.py` aus dem privaten Werkzeug-Repository des Betreibers:

```
git fetch origin
python3 <werkzeuge>/oeffentlich_check.py . --basis origin/dke --text <pr-text.md> --gitleaks <pfad> < <namensliste>
```

- Hochgeladen wird nur bei Exit 0 und nur der Commit, den die Ausgabe nennt.
- Die Ausgabe wird gelesen, nicht nur bestätigt: „NEU“ Wort für Wort, die Stellen unter „ZEILEN“ in der
  Änderung (`git log -p origin/dke..HEAD`). Was nicht eindeutig unbedenklich ist, geht erst nach Rückfrage
  beim Betreiber hinaus.
- Die Namensliste kommt über die Standardeingabe und steht in keiner Datei.
- Nach dem Zusammenführen von Änderungen aus dem Originalprojekt dazu `--bekannt upstream/master`.
- Fehlt das Werkzeug oder die Liste, wird nicht hochgeladen.

## Was nicht hierher gehört

- Namen von Personen, Kunden und Anlagen, interne Adressen, Zugangsdaten, Messwerte aus einer echten Anlage
- Links auf Sitzungen, Projekte oder interne Dokumente, auch nicht in Commits und Pull Requests
- eine private Mailadresse in Commits; verwendet wird die noreply-Adresse von GitHub

Die Prüfung mit Gitleaks in `dke-ci` ist nur das zweite Netz: Sie läuft erst, wenn der Zweig schon
öffentlich ist, und kennt keine Namen.
