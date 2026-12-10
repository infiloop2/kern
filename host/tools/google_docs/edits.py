"""Supported Google Docs batchUpdate request bodies."""

from host.tools.json_types import JSONObject
from host.tools.shared.inputs import schema

STRING: JSONObject = {"type": "string"}
BOOL: JSONObject = {"type": "boolean"}
INDEX: JSONObject = {"type": "integer"}
POSITIVE: JSONObject = {"type": "integer"}
SEGMENT: JSONObject = {"tabId": STRING, "segmentId": STRING}
LOCATION = schema({**SEGMENT, "index": INDEX}, ["index"])
PLACEMENT: JSONObject = {"location": LOCATION, "endOfSegmentLocation": schema(SEGMENT)}
RANGE = schema({**SEGMENT, "startIndex": INDEX, "endIndex": INDEX}, ["startIndex", "endIndex"])
MEASURE = schema({"magnitude": {"type": "number"}, "unit": {"type": "string", "enum": ["PT"]}}, ["magnitude", "unit"])
RGB = schema({key: {"type": "number"} for key in ("red", "green", "blue")})
COLOR = schema({"color": schema({"rgbColor": RGB})})
CELL = schema({"tableStartLocation": LOCATION, "rowIndex": INDEX, "columnIndex": INDEX}, ["tableStartLocation", "rowIndex", "columnIndex"])
CELLS = schema({"tableCellLocation": CELL, "rowSpan": POSITIVE, "columnSpan": POSITIVE}, ["tableCellLocation", "rowSpan", "columnSpan"])
TEXT = schema({"bold": BOOL, "italic": BOOL, "underline": BOOL, "strikethrough": BOOL,
               "fontSize": MEASURE, "foregroundColor": COLOR, "backgroundColor": COLOR,
               "weightedFontFamily": schema({"fontFamily": STRING, "weight": INDEX}),
               "link": schema({"url": STRING}), "baselineOffset": STRING})
PARAGRAPH = schema({"namedStyleType": STRING, "alignment": STRING, "lineSpacing": {"type": "number"},
                    **{key: MEASURE for key in ("spaceAbove", "spaceBelow", "indentStart", "indentEnd", "indentFirstLine")}})
CELL_STYLE = schema({"backgroundColor": COLOR, "contentAlignment": STRING,
                     **{key: MEASURE for key in ("paddingTop", "paddingBottom", "paddingLeft", "paddingRight")}})
OPERATIONS: dict[str, JSONObject] = {
    "insertText": schema({**PLACEMENT, "text": STRING}, ["text"]),
    "replaceAllText": schema({"containsText": schema({"text": STRING, "matchCase": BOOL}, ["text"]),
                              "replaceText": STRING, "tabsCriteria": schema({"tabIds": {"type": "array", "items": STRING}})},
                             ["containsText", "replaceText"]),
    "deleteContentRange": schema({"range": RANGE}, ["range"]),
    "updateTextStyle": schema({"range": RANGE, "textStyle": TEXT, "fields": STRING}, ["range", "textStyle", "fields"]),
    "updateParagraphStyle": schema({"range": RANGE, "paragraphStyle": PARAGRAPH, "fields": STRING}, ["range", "paragraphStyle", "fields"]),
    "createParagraphBullets": schema({"range": RANGE, "bulletPreset": STRING}, ["range", "bulletPreset"]),
    "deleteParagraphBullets": schema({"range": RANGE}, ["range"]),
    "insertPageBreak": schema(PLACEMENT),
    "insertTable": schema({**PLACEMENT, "rows": POSITIVE, "columns": POSITIVE}, ["rows", "columns"]),
    "insertTableRow": schema({"tableCellLocation": CELL, "insertBelow": BOOL}, ["tableCellLocation"]),
    "insertTableColumn": schema({"tableCellLocation": CELL, "insertRight": BOOL}, ["tableCellLocation"]),
    "deleteTableRow": schema({"tableCellLocation": CELL}, ["tableCellLocation"]),
    "deleteTableColumn": schema({"tableCellLocation": CELL}, ["tableCellLocation"]),
    "mergeTableCells": schema({"tableRange": CELLS}, ["tableRange"]),
    "unmergeTableCells": schema({"tableRange": CELLS}, ["tableRange"]),
    "updateTableCellStyle": schema({"tableRange": CELLS, "tableStartLocation": LOCATION, "tableCellStyle": CELL_STYLE,
                                    "fields": STRING}, ["tableCellStyle", "fields"]),
    "updateTableColumnProperties": schema(
        {"tableStartLocation": LOCATION, "columnIndices": {"type": "array", "items": INDEX},
         "tableColumnProperties": schema({"widthType": STRING, "width": MEASURE}), "fields": STRING},
        ["tableStartLocation", "tableColumnProperties", "fields"],
    ),
    "pinTableHeaderRows": schema({"tableStartLocation": LOCATION, "pinnedHeaderRowsCount": INDEX},
                                 ["tableStartLocation", "pinnedHeaderRowsCount"]),
}

HEADER = schema({"type": {"type": "string", "enum": ["DEFAULT"]}, "sectionBreakLocation": LOCATION}, ["type"])
DOCUMENT_STYLE = schema({
    **{key: MEASURE for key in ("marginTop", "marginBottom", "marginLeft", "marginRight", "marginHeader", "marginFooter")},
    "pageSize": schema({"height": MEASURE, "width": MEASURE}),
    "background": schema({"color": COLOR}), "useFirstPageHeaderFooter": BOOL,
})
OPERATIONS.update({
    "updateTableRowStyle": schema({"tableStartLocation": LOCATION, "rowIndices": {"type": "array", "items": INDEX},
                                   "tableRowStyle": schema({"minRowHeight": MEASURE, "preventOverflow": BOOL}),
                                   "fields": STRING}, ["tableStartLocation", "tableRowStyle", "fields"]),
    "insertSectionBreak": schema({**PLACEMENT, "sectionType": {"type": "string", "enum": ["CONTINUOUS", "NEXT_PAGE"]}}),
    "createHeader": HEADER,
    "createFooter": HEADER,
    "createFootnote": schema(PLACEMENT),
    "updateDocumentStyle": schema({"documentStyle": DOCUMENT_STYLE, "tabId": STRING, "fields": STRING},
                                  ["documentStyle", "fields"]),
})
