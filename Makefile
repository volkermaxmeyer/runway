# Runway — bauen & installieren
# Single source of truth: runway.py (Version in setup.py). Alles andere ist abgeleitet.

VENV := ./venv/bin
APP  := dist/Runway.app
DEST := /Applications/Runway.app

.PHONY: install build run test smoke icon clean

# Bauen + nach /Applications deployen + neu starten. Der eine Befehl, der Drift verhindert.
# Zum Schluss der Rauchtest gegen die echte Maschine, mit führendem '-' aufgerufen:
# ein rotes Ergebnis darf den Deploy nicht als gescheitert ausweisen — installiert
# wurde ja korrekt, es tut nur nicht, was es soll. Zwei verschiedene Aussagen.
install: build
	-pkill -x Runway
	ditto $(APP) $(DEST)
	touch $(DEST)               # ditto behält altes Bundle-Datum → sonst cached macOS das alte Icon
	open $(DEST)
	@echo "✓ Runway installiert → $(DEST)"
	@-$(VENV)/python smoke_test.py

build: clean
	$(VENV)/python setup.py py2app

run:                            # ohne Bundle direkt starten (Menü zeigt dann 'dev')
	$(VENV)/python runway.py

test:                           # Regressionsnetz — setzt `pip install -r requirements-dev.txt` voraus
	$(VENV)/pytest -q

smoke:                          # Rauchtest gegen die echte Maschine (läuft auch nach `make install`)
	$(VENV)/python smoke_test.py

icon:
	$(VENV)/python make_icon.py

clean:
	rm -rf build dist
