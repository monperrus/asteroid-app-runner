/*
 * Runner — running app for AsteroidOS (Huawei Watch 2 / sawfish).
 *
 * Shows pace (min/km) as the headline number, with distance, elapsed time and
 * live heart rate below, and records the run to disk. The app itself holds no
 * sensor: it starts/stops the `run-recorder.service` user unit over D-Bus and
 * polls the 5-line status file that unit publishes (see run-recorder.py).
 *
 * The clock ticks locally from the run's start timestamp rather than from the
 * status file, so it advances smoothly at 1 Hz; the file is the source of
 * truth for everything else, and a file that stops advancing is reported as a
 * stalled recorder instead of being papered over by the local clock.
 *
 * Conventions from ../qml.md: Dims-based sizing, everything inside the
 * inscribed circle of the 390x390 round screen.
 *
 * The root is a fullscreen Window wrapping Application, NOT Application on its
 * own: /usr/bin/qml gives a bare root item its default 500x500 window, which
 * on this 390x390 watch overflows right and bottom and puts a bottom-anchored
 * control 75 px below the visible area. With the Window the root really is
 * 390x390 (verified on the watch).
 */
import QtQuick
import QtQuick.Window
import org.asteroid.controls
import Nemo.KeepAlive
import Nemo.DBus 2.0

Window {
    id: root
    visible: true
    visibility: Window.FullScreen

    Application {
        id: app
        anchors.fill: parent
        centerColor: running ? "#2A4A33" : "#314764"
        outerColor: "#07111E"

        Behavior on centerColor { ColorAnimation { duration: 400 } }

        // Resolved from this file's own URL rather than hardcoding a home
        // directory: installed at ~/.local/share/qml-apps/runner.qml, "../runs"
        // is ~/.local/share/runs whoever the user is.
        readonly property string runsDir: "" + Qt.resolvedUrl("../runs")
        readonly property string statusFile: runsDir + "/current"
        readonly property string commandFile: runsDir + "/command"
        readonly property string unit: "run-recorder.service"

        property bool running: false
        // Set once the recorder has been seen running in this session: only then
        // do the numbers on screen belong to a run the user actually started.
        // Without it, opening the app would show a frozen clock from a stale
        // `stopped` status file left by an earlier run.
        property bool sawRun: false
        property double startedAt: 0     // unix seconds, from the status file
        property double nowSec: 0        // local clock, ticked at 1 Hz
        property int fileElapsed: 0      // elapsed as last published by the recorder
        property real distanceM: 0
        property int paceSPerKm: 0       // 0 = not enough movement yet
        property int bpm: 0
        property bool fixed: false
        property string sats: "-"
        property string errorText: ""
        // StartUnit/StopUnit are asynchronous and the status file is still the old
        // one for a moment; ignore its state until the recorder has caught up.
        property double commandUntil: 0
        // The tap that opens the tile can still be in flight when the app maps its
        // window; without this the launch itself would start a run. The button
        // shows itself as inactive until it is armed.
        property bool armed: false
        // Set when the button is tapped while running, so the UI can say why
        // nothing happened. Stopping needs a hold.
        property double hintUntil: 0

        Timer {
            interval: 700
            running: true
            onTriggered: app.armed = true
        }

        readonly property int elapsed: running && startedAt > 0
                                       ? Math.max(0, Math.floor(nowSec - startedAt))
                                       : (sawRun ? fileElapsed : 0)

        function two(n) { return n < 10 ? "0" + n : "" + n }

        function clock(s) {
            var h = Math.floor(s / 3600)
            var m = Math.floor((s % 3600) / 60)
            return (h > 0 ? h + ":" + two(m) : "" + m) + ":" + two(s % 60)
        }

        function paceText() {
            if (!sawRun || paceSPerKm <= 0)
                return "--:--"
            return Math.floor(paceSPerKm / 60) + ":" + two(paceSPerKm % 60)
        }

        function distanceText() {
            var m = sawRun ? distanceM : 0
            return (m / 1000).toFixed(m < 10000 ? 2 : 1)
        }

        function stateText() {
            if (nowSec < hintUntil)
                return "hold to stop"
            if (running) {
                if (fixed)
                    return "GPS " + (sats === "-" ? "fixed" : sats + " sats")
                return sats === "-" ? "GPS unavailable" : "no GPS fix \u00b7 " + sats + " sats"
            }
            return sawRun ? "stopped" : "ready"
        }

        // --- clock + status file polling ----------------------------------------
        // Reading the file needs QML_XHR_ALLOW_FILE_READ=1 (qml-run-runner sets it).
        Timer {
            interval: 1000
            running: true
            repeat: true
            triggeredOnStart: true
            onTriggered: { app.nowSec = Date.now() / 1000; app.poll() }
        }

        function poll() {
            var request = new XMLHttpRequest()
            request.onreadystatechange = function() {
                if (request.readyState !== XMLHttpRequest.DONE)
                    return
                var lines = ("" + request.responseText).split("\n")
                if (lines.length < 5)
                    return   // never recorded yet: stay in the "ready" state
                var head = lines[0].split(" ")
                var isRunning = head[0] === "running"
                app.startedAt = parseFloat(head[1]) || 0
                app.fileElapsed = parseInt(head[2]) || 0
                app.distanceM = parseFloat(lines[1]) || 0
                app.paceSPerKm = lines[2] === "-" ? 0 : (parseInt(lines[2]) || 0)
                app.bpm = lines[3] === "-" ? 0 : (parseInt(lines[3]) || 0)
                var gps = lines[4].split(" ")
                app.fixed = gps[0] === "1"
                app.sats = gps.length > 1 ? gps[1] : "-"

                if (app.nowSec < app.commandUntil)
                    return   // a start/stop is still in flight
                if (isRunning) {
                    app.running = true
                    app.sawRun = true
                    // The recorder is running, so whichever path got it there
                    // worked; a failure reported by the other one is noise.
                    app.errorText = ""
                    // The recorder writes every second; if its own elapsed falls
                    // far behind the wall clock it has stalled, and the local
                    // clock must not keep pretending the run is fine.
                    if (app.nowSec - app.startedAt - app.fileElapsed > 10) {
                        app.running = false
                        app.errorText = "recorder stalled"
                    }
                } else {
                    app.running = false
                }
            }
            request.open("GET", statusFile + "?t=" + Date.now())
            request.send()
        }

        // --- start/stop the recorder unit ---------------------------------------
        // Two independent paths, because a QML app cannot spawn a process and
        // neither path can be tested from inside the app:
        //   1. StartUnit/StopUnit on systemd's session bus (immediate, and the
        //      only one that can report an error back to the user);
        //   2. writing one word to the command file, which run-control.path picks
        //      up and turns into the same systemctl call.
        // Both are issued on every tap. Whichever works, the run starts; starting
        // an already-active unit is a no-op, so doing both is harmless.
        function sendCommand(command) {
            var request = new XMLHttpRequest()
            request.onreadystatechange = function() {
                if (request.readyState === XMLHttpRequest.DONE && request.status >= 400)
                    console.warn("command file write failed", request.status)
            }
            // Needs QML_XHR_ALLOW_FILE_WRITE=1 (qml-run-runner sets it).
            request.open("PUT", commandFile)
            request.send(command + " " + Math.floor(Date.now() / 1000) + "\n")
        }

        DBusInterface {
            id: systemd
            service: "org.freedesktop.systemd1"
            path: "/org/freedesktop/systemd1"
            iface: "org.freedesktop.systemd1.Manager"
            bus: DBus.SessionBus
            // Reported on screen, never used to gate the tap: a wrong status
            // reading must not be able to make the app inert (gotcha 12).
            watchServiceStatus: true
            onStatusChanged: console.info("systemd1 status", status)
        }

        function startRun() {
            errorText = ""
            nowSec = Date.now() / 1000
            commandUntil = nowSec + 5
            sendCommand("start")
            systemd.typedCall("StartUnit",
                [{ "type": "s", "value": unit }, { "type": "s", "value": "replace" }],
                function() {
                    app.running = true
                    app.sawRun = true
                    // Show a clean run immediately; the recorder's own start
                    // timestamp replaces this on the next poll.
                    app.startedAt = Date.now() / 1000
                    app.distanceM = 0
                    app.paceSPerKm = 0
                },
                function(error, message) {
                    app.commandUntil = 0
                    app.errorText = message || "cannot start recorder"
                    console.warn("StartUnit failed", error, message)
                })
        }

        function stopRun() {
            errorText = ""
            nowSec = Date.now() / 1000
            commandUntil = nowSec + 5
            sendCommand("stop")
            systemd.typedCall("StopUnit",
                [{ "type": "s", "value": unit }, { "type": "s", "value": "replace" }],
                function() {
                    app.running = false
                    app.fileElapsed = app.elapsed
                },
                function(error, message) {
                    app.commandUntil = 0
                    app.errorText = message || "cannot stop recorder"
                    console.warn("StopUnit failed", error, message)
                })
        }

        // Keep the screen alive while recording; let it blank when idle.
        //
        // Note this is currently a no-op on AsteroidOS: mce refuses a display
        // blanking pause while the touchscreen lock is on, and lipstick's
        // unlockScreen() never tells mce it unlocked, so the tklock is always
        // on from mce's point of view. The screen blanks ~30 s into a run and
        // a double-tap wakes it. That is the cheaper behaviour anyway -- the
        // display, not GPS+PPG, is most of what a run costs (battery-tests.md
        // run 5) -- so this is left as the statement of intent it is, and will
        // start working if lipstick is fixed.
        DisplayBlanking { preventBlanking: app.running }

        // --- UI ------------------------------------------------------------------
        Column {
            anchors.horizontalCenter: parent.horizontalCenter
            y: Dims.h(4)
            width: Dims.w(80)
            spacing: Dims.h(1)

            // pace — the headline number
            Label {
                width: parent.width
                horizontalAlignment: Text.AlignHCenter
                text: app.paceText()
                font.pixelSize: Dims.l(22)
                font.styleName: "Medium"
                opacity: app.running ? 1.0 : 0.75
            }
            Label {
                width: parent.width
                horizontalAlignment: Text.AlignHCenter
                text: "min/km"
                font.pixelSize: Dims.l(5)
                color: "#B8B8B8"
            }

            // distance + elapsed time side by side
            Row {
                anchors.horizontalCenter: parent.horizontalCenter
                spacing: Dims.w(10)

                Column {
                    Label {
                        anchors.horizontalCenter: parent.horizontalCenter
                        text: app.distanceText()
                        font.pixelSize: Dims.l(13)
                    }
                    Label {
                        anchors.horizontalCenter: parent.horizontalCenter
                        text: "km"
                        font.pixelSize: Dims.l(5)
                        color: "#B8B8B8"
                    }
                }
                Column {
                    Label {
                        anchors.horizontalCenter: parent.horizontalCenter
                        text: app.clock(app.elapsed)
                        font.pixelSize: Dims.l(13)
                    }
                    Label {
                        anchors.horizontalCenter: parent.horizontalCenter
                        text: "time"
                        font.pixelSize: Dims.l(5)
                        color: "#B8B8B8"
                    }
                }
            }

            // heart rate + run state
            Row {
                anchors.horizontalCenter: parent.horizontalCenter
                spacing: Dims.w(6)

                Label {
                    // A bpm left in the status file by an earlier run is not a
                    // current reading; only show one for a run of this session.
                    readonly property bool live: app.sawRun && app.bpm > 0
                    text: (live ? app.bpm : "--") + " bpm"
                    font.pixelSize: Dims.l(7)
                    color: live ? "#FF4B3E" : "#7A7A7A"
                }
                Label {
                    text: app.stateText()
                    font.pixelSize: Dims.l(7)
                    color: app.running ? (app.fixed ? "#7ED321" : "#FFB300") : "#7A7A7A"
                }
            }

            Label {
                width: parent.width
                horizontalAlignment: Text.AlignHCenter
                text: app.errorText
                visible: app.errorText !== ""
                wrapMode: Text.Wrap
                font.pixelSize: Dims.l(5)
                color: "#FF4B3E"
            }
        }

        // One explicit, labelled control. It is deliberately *not* a full-screen
        // tap area: the tap that launches the tile would otherwise start a run by
        // itself, and an icon-only button at the bottom of a round screen is too
        // easy to miss (gotcha 12 in ../qml.md).
        Rectangle {
            id: actionButton
            anchors.horizontalCenter: parent.horizontalCenter
            anchors.bottom: parent.bottom
            anchors.bottomMargin: Dims.h(5)
            width: Dims.w(46)
            height: Dims.h(15)
            radius: height / 2
            color: tap.pressed ? (app.running ? "#8E2C22" : "#245F3E")
                               : (app.running ? "#B3382C" : "#2E7D4F")
            opacity: app.armed ? 1.0 : 0.5
            Behavior on opacity { NumberAnimation { duration: 200 } }

            Label {
                anchors.centerIn: parent
                text: app.running ? (tap.pressed ? "HOLD" : "STOP") : "START"
                font.pixelSize: Dims.l(9)
                font.styleName: "Medium"
                color: "white"
            }

            MouseArea {
                id: tap
                anchors.fill: parent
                enabled: app.armed

                // Starting is one tap; stopping needs a deliberate hold.
                // On 2026-09-06 a single stray touch ended a 94-minute run at
                // 13:41:36 -- the journal shows both halves of stopRun(), so it
                // was a real click, not a crash -- and the only feedback was the
                // word "stopped", so it went unnoticed. `armed` does not help
                // here: it is a one-shot 700 ms timer that only guards the tap
                // which launched the tile.
                pressAndHoldInterval: 1000
                property bool heldFired: false

                onPressed: heldFired = false
                onPressAndHold: {
                    if (!app.running)
                        return
                    heldFired = true
                    app.stopRun()
                }
                onClicked: {
                    // Whether Qt suppresses clicked after pressAndHold has
                    // varied between versions; do not depend on it.
                    if (heldFired)
                        return
                    if (app.running)
                        app.hintUntil = app.nowSec + 2
                    else
                        app.startRun()
                }
            }
        }
    }
}
