import QtQuick
import QtQuick.Controls

Button {
    id: control
    property bool selected: false
    property color accentColor: "#4f8cff"

    implicitHeight: 34
    leftPadding: 14
    rightPadding: 10
    font.pixelSize: 12
    contentItem: Text {
        text: control.text
        color: control.selected ? "#ffffff" : "#b6bac1"
        verticalAlignment: Text.AlignVCenter
        horizontalAlignment: Text.AlignLeft
        font: control.font
    }
    background: Rectangle {
        radius: 3
        color: control.selected ? "#2a3445" : (control.hovered ? "#25282d" : "transparent")
        border.color: control.selected ? control.accentColor : "transparent"
        border.width: control.selected ? 1 : 0
    }
}
