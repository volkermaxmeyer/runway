from setuptools import setup

APP = ["runway.py"]
OPTIONS = {
    "iconfile": "icon.icns",
    "plist": {
        "CFBundleName": "Runway",
        "CFBundleDisplayName": "Runway",
        "CFBundleIdentifier": "com.volkermaxmeyer.runway",
        "CFBundleShortVersionString": "1.6.1",
        "LSUIElement": True,  # Menubar-App: kein Dock-Icon
        # Pflicht, damit macOS die Automation-Freigabe überhaupt anbietet.
        # Englisch wie alles, was Nutzer sehen — der Text steht im Systemdialog.
        "NSAppleEventsUsageDescription":
            "Runway brings the Terminal window of a running "
            "Claude Code session to the front.",
    },
    "packages": ["rumps"],
}

setup(
    app=APP,
    name="Runway",
    options={"py2app": OPTIONS},
    setup_requires=["py2app"],
)
