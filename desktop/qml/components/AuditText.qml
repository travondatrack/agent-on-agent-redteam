import QtQuick
import QtQuick.Controls
import QtQuick.Layouts

Label {
    readonly property bool plainText: textFormat === Text.PlainText
    textFormat: Text.PlainText
    wrapMode: Text.WrapAnywhere
    Layout.fillWidth: true
}
