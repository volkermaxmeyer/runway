from setuptools import setup

APP = ["runway.py"]
OPTIONS = {
    "iconfile": "icon.icns",
    "plist": {
        "CFBundleName": "Runway",
        "CFBundleDisplayName": "Runway",
        "CFBundleIdentifier": "com.volkermaxmeyer.runway",
        "CFBundleShortVersionString": "1.5.1",
        "LSUIElement": True,  # Menubar-App: kein Dock-Icon
        # Pflicht, damit macOS die Automation-Freigabe überhaupt anbietet.
        "NSAppleEventsUsageDescription":
            "Runway holt das Terminal-Fenster einer laufenden "
            "Claude-Code-Session nach vorn.",
    },
    "packages": ["rumps"],
}

setup(
    app=APP,
    name="Runway",
    options={"py2app": OPTIONS},
    setup_requires=["py2app"],
)
