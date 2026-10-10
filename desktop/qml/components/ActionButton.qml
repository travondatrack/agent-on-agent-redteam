import QtQuick
import QtQuick.Controls

Button {
    id: control
    property bool primary: false
    property color accentColor: "#4f8cff"
    property color surfaceColor: "#25282d"
    property color borderColor: "#3a3f46"

    implicitHeight: 30
    leftPadding: 12
    rightPadding: 12
    font.pixelSize: 12
    palette.buttonText: enabled ? "#e6e8eb" : "#767b83"
    background: Rectangle {
        radius: 3
        color: control.down
               ? (control.primary ? "#376dcc" : "#30343a")
               : (control.primary ? control.accentColor : control.surfaceColor)
        border.color: control.primary ? control.accentColor : control.borderColor
        border.width: 1
    }
}
