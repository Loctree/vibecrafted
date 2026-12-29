  function isStatusMark(ch) {
    return (
      ch === " " ||
      ch === "x" ||
      ch === "X" ||
      ch === "~" ||
      ch === "!" ||
      ch === "?"
    );
  }

  function isStandaloneStatusToken(inner) {
    return (
      inner.length === 3 &&
      inner.charAt(0) === "[" &&
      isStatusMark(inner.charAt(1)) &&
      inner.charAt(2) === "]"
    );
  }

  function getLineSpans(src) {
    var spans = [];
    var pos = 0;
    var len = src.length;
    if (len === 0) return spans;
    while (pos < len) {
      var nl = src.indexOf("\n", pos);
      if (nl < 0) {
        var cEnd = len > pos && src.charAt(len - 1) === "\r" ? len - 1 : len;
        spans.push({ start: pos, contentEnd: cEnd, end: len });
        break;
      }
      var contentEnd = nl > pos && src.charAt(nl - 1) === "\r" ? nl - 1 : nl;
      spans.push({ start: pos, contentEnd: contentEnd, end: nl + 1 });
      pos = nl + 1;
    }
    return spans;
  }

  // Leading YAML frontmatter ONLY when line 0 is "---" (ignoring "\r") AND
  // there is a later closing line "---" (ignoring "\r").
  function findFrontmatterEnd(lines) {
    if (lines.length < 2 || lines[0] !== "---") return -1;
    for (var i = 1; i < lines.length; i++) {
      if (lines[i] === "---") return i;
    }
    return -1;
  }

  function findFrontmatterSpanEnd(src, spans) {
    if (spans.length < 2) return -1;
    if (src.slice(spans[0].start, spans[0].contentEnd) !== "---") return -1;
    for (var i = 1; i < spans.length; i++) {
      if (src.slice(spans[i].start, spans[i].contentEnd) === "---") return i;
    }
    return -1;
  }

  function matchFenceOpen(line) {
    var m = line.match(/^( {0,3})(`{3,}|~{3,})(.*)$/);
    if (!m) return null;
    var fence = m[2];
    var ch = fence.charAt(0);
    var rest = m[3];
    // CommonMark §4.5: backtick fence info string cannot contain backticks.
    if (ch === "`" && rest.indexOf("`") >= 0) return null;
    return { char: ch, len: fence.length, lang: rest.trim() };
  }

  function isFenceClose(line, open) {
    var i = 0;
    var spaces = 0;
    while (i < line.length && line.charAt(i) === " " && spaces < 4) {
      spaces++;
      i++;
    }
    if (spaces > 3) return false;
    var count = 0;
    while (i < line.length && line.charAt(i) === open.char) {
      count++;
      i++;
    }
    if (count < open.len) return false;
    while (i < line.length) {
      var c = line.charAt(i);
      if (c !== " " && c !== "\t") return false;
      i++;
    }
    return true;
  }

  // Find a closing backtick run of exact length `n` (not adjacent to "`") on
  // the same line so mdToHtml (line-scoped inline()), stripCommentsOutsideCode,
  // scanStatusMatches, and Rust stay in exact parity.
  function findClosingBackticks(str, from, n) {
    var len = str.length;
    var k = from;
    while (k < len) {
      var ch = str.charAt(k);
      if (ch === "\n") return -1;
      if (ch === "`") {
        var end = k;
        while (end < len && str.charAt(end) === "`") end++;
        if (end - k === n) return k;
        k = end;
        continue;
      }
      k++;
    }
    return -1;
  }

  // Strip HTML comments outside inline code spans (single and multi-backtick).
  function stripCommentsOutsideCode(str) {
    var out = [];
    var i = 0;
    var len = str.length;
    var plainStart = 0;
    while (i < len) {
      var ch = str.charAt(i);
      if (ch === "`") {
        var j = i;
        while (j < len && str.charAt(j) === "`") j++;
        var n = j - i;
        var close = findClosingBackticks(str, j, n);
        if (close >= 0) {
          i = close + n;
        } else {
          i = j;
        }
        continue;
      }
      if (
        ch === "<" &&
        i + 3 < len &&
        str.slice(i, i + 4) === "<!--"
      ) {
        var commentEnd = str.indexOf("-->", i + 4);
        if (commentEnd >= 0) {
          if (i > plainStart) out.push(str.slice(plainStart, i));
          i = commentEnd + 3;
          plainStart = i;
          continue;
        }
        i += 4;
        continue;
      }
      i++;
    }
    if (len > plainStart) out.push(str.slice(plainStart));
    return out.join("");
  }

  // Unified status token scanner shared by findStatusMatches/replaceStatusOcc.
  // Skips closed leading YAML frontmatter, fenced code blocks, opaque inline
  // code spans, and HTML comments outside code.
  function scanStatusMatches(src) {
    var text = String(src || "");
    var spans = getLineSpans(text);
    var fmClose = findFrontmatterSpanEnd(text, spans);
    var bodyStartIdx = fmClose >= 0 ? fmClose + 1 : 0;

    var chunks = [];
    var open = null;
    var chunkStart = -1;
    var chunkEnd = -1;
    for (var li = bodyStartIdx; li < spans.length; li++) {
      var sp = spans[li];
      var lineStr = text.slice(sp.start, sp.contentEnd);
      if (open !== null) {
        if (isFenceClose(lineStr, open)) open = null;
        continue;
      }
      var maybeOpen = matchFenceOpen(lineStr);
      if (maybeOpen !== null) {
        if (chunkStart >= 0) {
          chunks.push([chunkStart, chunkEnd]);
          chunkStart = -1;
        }
        open = maybeOpen;
        continue;
      }
      if (chunkStart < 0) chunkStart = sp.start;
      chunkEnd = sp.end;
    }
    if (chunkStart >= 0) chunks.push([chunkStart, chunkEnd]);

    var hits = [];
    for (var ci = 0; ci < chunks.length; ci++) {
      var base = chunks[ci][0];
      var chunk = text.slice(base, chunks[ci][1]);
      var i = 0;
      var len = chunk.length;
      while (i < len) {
        var ch = chunk.charAt(i);
        if (ch === "`") {
          var j = i;
          while (j < len && chunk.charAt(j) === "`") j++;
          var n = j - i;
          var close = findClosingBackticks(chunk, j, n);
          if (close >= 0) {
            var inner = chunk.slice(j, close);
            if (n === 1 && isStandaloneStatusToken(inner)) {
              hits.push({
                index: base + i,
                length: close + 1 - i,
                mark: normalizeMark(inner.charAt(1)),
                raw: chunk.slice(i, close + 1),
                backticked: true,
              });
            }
            i = close + n;
          } else {
            i = j;
          }
          continue;
        }
        if (ch === "<" && i + 3 < len && chunk.slice(i, i + 4) === "<!--") {
          var commentEnd = chunk.indexOf("-->", i + 4);
          if (commentEnd >= 0) {
            i = commentEnd + 3;
            continue;
          }
          i += 4;
          continue;
        }
        if (
          ch === "[" &&
          i + 2 < len &&
          isStatusMark(chunk.charAt(i + 1)) &&
          chunk.charAt(i + 2) === "]"
        ) {
          hits.push({
            index: base + i,
            length: 3,
            mark: normalizeMark(chunk.charAt(i + 1)),
            raw: chunk.slice(i, i + 3),
            backticked: false,
          });
          i += 3;
          continue;
        }
        i++;
      }
    }
    return hits;
  }

  // Exact YAML 1.2 §8.1.2/§8.1.3 block scalar collection, folding, and chomping.
  function parseYamlBlockScalar(fm, startIdx, keyIndent, style, chomp, indentHint) {
    var rawLines = [];
    var fi = startIdx;
    var explicitIndent = indentHint > 0 ? keyIndent + indentHint : 0;
    while (fi < fm.length) {
      var nextLine = fm[fi];
      if (/^[ \t]*$/.test(nextLine)) {
        rawLines.push(nextLine);
        fi++;
        continue;
      }
      var lead = nextLine.match(/^[ \t]*/)[0].length;
      if (explicitIndent > 0 ? lead < explicitIndent : lead <= keyIndent) {
        break;
      }
      rawLines.push(nextLine);
      fi++;
    }

    var baseIndent = explicitIndent;
    if (!baseIndent) {
      for (var bi = 0; bi < rawLines.length; bi++) {
        if (!/^[ \t]*$/.test(rawLines[bi])) {
          baseIndent = rawLines[bi].match(/^[ \t]*/)[0].length;
          break;
        }
      }
    }

    var stripped = rawLines.map(function (bl) {
      if (/^[ \t]*$/.test(bl)) {
        return bl.length > baseIndent ? bl.slice(baseIndent) : "";
      }
      var leadLen = bl.match(/^[ \t]*/)[0].length;
      return bl.slice(Math.min(baseIndent, leadLen));
    });

    var lastNonEmpty = -1;
    for (var li = stripped.length - 1; li >= 0; li--) {
      if (!/^[ \t]*$/.test(stripped[li])) {
        lastNonEmpty = li;
        break;
      }
    }

    if (lastNonEmpty < 0) {
      return {
        value: chomp === "+" ? "\n".repeat(stripped.length) : "",
        nextIndex: fi,
      };
    }

    var content = stripped.slice(0, lastNonEmpty + 1);
    var trailingEmptyCount = stripped.length - (lastNonEmpty + 1);
    var body;
    if (style === "|") {
      body = content.join("\n");
    } else {
      var parts = [];
      var pendingBlanks = 0;
      var seenNonEmpty = false;
      var prevMoreIndented = false;
      for (var ci = 0; ci < content.length; ci++) {
        var cl = content[ci];
        if (cl === "") {
          if (!seenNonEmpty) {
            parts.push("\n");
          } else {
            pendingBlanks++;
          }
          continue;
        }
        var isMoreIndented = /^[ \t]/.test(cl);
        if (seenNonEmpty) {
          if (prevMoreIndented || isMoreIndented) {
            parts.push("\n".repeat(pendingBlanks + 1));
          } else if (pendingBlanks > 0) {
            parts.push("\n".repeat(pendingBlanks));
          } else {
            parts.push(" ");
          }
        }
        parts.push(cl);
        seenNonEmpty = true;
        prevMoreIndented = isMoreIndented;
        pendingBlanks = 0;
      }
      body = parts.join("");
    }

    var value;
    if (chomp === "-") {
      value = body;
    } else if (chomp === "+") {
      value = body + "\n".repeat(1 + trailingEmptyCount);
    } else {
      value = body + "\n";
    }
    return { value: value, nextIndex: fi };
  }

  function formatEmphasis(s) {
    var t = s;
    t = t.replace(/\*\*([^*]+)\*\*/g, "<strong>$1</strong>");
    t = t.replace(/(^|[^\*])\*([^*]+)\*(?!\*)/g, "$1<em>$2</em>");
    t = t.replace(
      /(^|[\s(\[&;,"'])_([^_\n]+?)_(?=$|[\s)\]&,"'.:;!?])/g,
      "$1<em>$2</em>"
    );
    return t;
  }

  function mdToHtml(src) {
    var text = String(src || "").replace(/\r\n/g, "\n");
    var occCounter = { n: 0 };
    var allLines = text.split("\n");
    var out = [];
    var bodyStartLine = 0;

    // Parse leading closed YAML frontmatter BEFORE HTML comment stripping so
    // YAML values retain literal comment text and never consume task indices.
    var fmClose = findFrontmatterEnd(allLines);
    if (fmClose > 0) {
      var fm = allLines.slice(1, fmClose);
      bodyStartLine = fmClose + 1;
      var fmEntries = [];
      var fi = 0;
      while (fi < fm.length) {
        var fl = fm[fi];
        if (!fl.trim().length || /^\s*#/.test(fl)) {
          fi++;
          continue;
        }
        var colon = fl.indexOf(":");
        if (colon < 0) {
          fmEntries.push({ key: null, value: fl.trim() });
          fi++;
          continue;
        }
        var keyIndent = fl.match(/^[ \t]*/)[0].length;
        var key = fl.slice(0, colon).trim();
        var rawVal = fl.slice(colon + 1).trim();
        var blockMatch = rawVal.match(
          /^([>|])(?:([+-])([1-9])?|([1-9])([+-])?)?(?:[ \t]+#.*)?[ \t]*$/
        );
        if (blockMatch) {
          var style = blockMatch[1];
          var chomp = blockMatch[2] || blockMatch[5] || "";
          var indentHint =
            blockMatch[3] || blockMatch[4]
              ? Number(blockMatch[3] || blockMatch[4])
              : 0;
          var parsedBlock = parseYamlBlockScalar(
            fm,
            fi + 1,
            keyIndent,
            style,
            chomp,
            indentHint
          );
          fmEntries.push({ key: key, value: parsedBlock.value });
          fi = parsedBlock.nextIndex;
          continue;
        }
        // Attach indented continuation lines (e.g. YAML lists or wrapped scalars).
        if (/^[ \t]+/.test(fm[fi + 1] || "")) {
          var cont = [];
          if (rawVal) cont.push(rawVal);
          fi++;
          while (fi < fm.length && (!fm[fi].trim().length || /^[ \t]+/.test(fm[fi]))) {
            if (fm[fi].trim().length) cont.push(fm[fi].trim());
            fi++;
          }
          fmEntries.push({ key: key, value: cont.join("\n") });
          continue;
        }
        fmEntries.push({ key: key, value: rawVal });
        fi++;
      }
      var rows = fmEntries
        .map(function (entry) {
          var valHtml = entry.value
            .split("\n")
            .map(function (vl) {
              return inline(vl, null);
            })
            .join("<br>");
          if (entry.key === null) {
            return (
              '<div class="md-fm-row"><span class="md-fm-val">' +
              valHtml +
              "</span></div>"
            );
          }
          return (
            '<div class="md-fm-row"><span class="md-fm-key">' +
            esc(entry.key) +
            '</span><span class="md-fm-val">' +
            valHtml +
            "</span></div>"
          );
        })
        .join("");
      out.push('<section class="md-frontmatter">' + rows + "</section>");
    }

    // Partition body lines into fenced code blocks vs contiguous text chunks.
    var bodyLines = allLines.slice(bodyStartLine);
    var chunks = [];
    var textBuf = [];
    var openFence = null;
    var fenceBody = [];
    for (var bi = 0; bi < bodyLines.length; bi++) {
      var curLine = bodyLines[bi];
      if (openFence !== null) {
        if (isFenceClose(curLine, openFence)) {
          chunks.push({
            type: "fence",
            lang: openFence.lang,
            body: fenceBody.join("\n"),
          });
          openFence = null;
          fenceBody = [];
        } else {
          fenceBody.push(curLine);
        }
        continue;
      }
      var opened = matchFenceOpen(curLine);
      if (opened !== null) {
        if (textBuf.length) {
          chunks.push({ type: "text", raw: textBuf.join("\n") });
          textBuf = [];
        }
        openFence = opened;
        fenceBody = [];
        continue;
      }
      textBuf.push(curLine);
    }
    if (openFence !== null) {
      chunks.push({
        type: "fence",
        lang: openFence.lang,
        body: fenceBody.join("\n"),
      });
    } else if (textBuf.length) {
      chunks.push({ type: "text", raw: textBuf.join("\n") });
    }

    function isTableSep(line) {
      return (
        /^\s*\|?[\s:|-]+\|[\s|:|-]+\|?\s*$/.test(line) &&
        /\|/.test(line) &&
        /-/.test(line)
      );
    }
    function isTableRow(line) {
      return /\|/.test(line) && !isTableSep(line);
    }
    function splitRow(line) {
      var s = line.trim();
      if (s.charAt(0) === "|") s = s.slice(1);
      if (s.charAt(s.length - 1) === "|") s = s.slice(0, -1);
      return s.split("|").map(function (c) {
        return c.trim();
      });
    }

    for (var ci = 0; ci < chunks.length; ci++) {
      var chunk = chunks[ci];
      if (chunk.type === "fence") {
        out.push(
          '<pre class="md-code"><code' +
            (chunk.lang ? ' data-lang="' + esc(chunk.lang) + '"' : "") +
            ">" +
            esc(chunk.body) +
            "</code></pre>"
        );
        continue;
      }

      var lines = stripCommentsOutsideCode(chunk.raw).split("\n");
      var i = 0;
      while (i < lines.length) {
        var line = lines[i];
        if (/^\s*$/.test(line)) {
          i++;
          continue;
        }
        var h = line.match(/^(#{1,6})\s+(.*)$/);
        if (h) {
          var lvl = h[1].length;
          out.push(
            "<h" + lvl + ">" + inline(h[2], occCounter) + "</h" + lvl + ">"
          );
          i++;
          continue;
        }
        if (/^(-{3,}|\*{3,}|_{3,})\s*$/.test(line)) {
          out.push("<hr>");
          i++;
          continue;
        }
        // GFM table: header + separator + body rows
        if (
          isTableRow(line) &&
          i + 1 < lines.length &&
          isTableSep(lines[i + 1])
        ) {
          var header = splitRow(line);
          i += 2;
          var bodyRows = [];
          while (i < lines.length && isTableRow(lines[i])) {
            bodyRows.push(splitRow(lines[i]));
            i++;
          }
          var thead =
            "<thead><tr>" +
            header
              .map(function (c) {
                return "<th>" + inline(c, occCounter) + "</th>";
              })
              .join("") +
            "</tr></thead>";
          var tbody =
            "<tbody>" +
            bodyRows
              .map(function (row) {
                return (
                  "<tr>" +
                  row
                    .map(function (c) {
                      return "<td>" + inline(c, occCounter) + "</td>";
                    })
                    .join("") +
                  "</tr>"
                );
              })
              .join("") +
            "</tbody>";
          out.push(
            '<div class="md-table-wrap"><table class="md-table">' +
              thead +
              tbody +
              "</table></div>"
          );
          continue;
        }
        if (/^>\s?/.test(line)) {
          var q = [];
          while (i < lines.length && /^>\s?/.test(lines[i])) {
            q.push(lines[i].replace(/^>\s?/, ""));
            i++;
          }
          // Preserve newlines inside quotes as <br>, never flatten to one line.
          out.push(
            "<blockquote>" +
              q
                .map(function (ql) {
                  return inline(ql, occCounter);
                })
                .join("<br>") +
              "</blockquote>"
          );
          continue;
        }
        if (/^\s*([-*+]|\d+\.)\s+/.test(line)) {
          var ordered = /^\s*\d+\.\s+/.test(line);
          var tag = ordered ? "ol" : "ul";
          var items = [];
          while (i < lines.length && /^\s*([-*+]|\d+\.)\s+/.test(lines[i])) {
            var rawItem = lines[i];
            var task = rawItem.match(/^(\s*[-*+]\s+)\[([ xX~!?])\]\s+(.*)$/);
            if (task) {
              var mark = normalizeMark(task[2]);
              var chip = statusChip(mark, occCounter.n++);
              items.push(
                '<li class="md-task md-task-' +
                  (mark === " "
                    ? "todo"
                    : mark === "?"
                      ? "maybe"
                      : mark === "!"
                        ? "blocked"
                        : mark === "~"
                          ? "run"
                          : "done") +
                  '">' +
                  chip +
                  " " +
                  inline(task[3], occCounter) +
                  "</li>"
              );
            } else {
              items.push(
                "<li>" +
                  inline(
                    rawItem.replace(/^\s*([-*+]|\d+\.)\s+/, ""),
                    occCounter
                  ) +
                  "</li>"
              );
            }
            i++;
          }
          out.push(
            "<" + tag + ' class="md-list">' + items.join("") + "</" + tag + ">"
          );
          continue;
        }
        // Paragraph: keep line breaks as <br>.
        var para = [];
        while (
          i < lines.length &&
          !/^\s*$/.test(lines[i]) &&
          !/^(#{1,6})\s+/.test(lines[i]) &&
          !/^>\s?/.test(lines[i]) &&
          !/^\s*([-*+]|\d+\.)\s+/.test(lines[i]) &&
          !/^(-{3,}|\*{3,}|_{3,})\s*$/.test(lines[i]) &&
          !(
            isTableRow(lines[i]) &&
            i + 1 < lines.length &&
            isTableSep(lines[i + 1])
          )
        ) {
          para.push(lines[i]);
          i++;
        }
        out.push(
          "<p>" +
            para
              .map(function (pl) {
                return inline(pl, occCounter);
              })
              .join("<br>") +
            "</p>"
        );
      }
    }
    return out.join("\n");

    function inline(s, counter) {
      var str = String(s);
      var allowStatus = counter !== null && counter !== undefined;
      var codes = [];
      var chips = [];
      var buf = "";
      var i = 0;
      var len = str.length;
      while (i < len) {
        var ch = str.charAt(i);
        if (ch === "`") {
          var j = i;
          while (j < len && str.charAt(j) === "`") j++;
          var n = j - i;
          var close = findClosingBackticks(str, j, n);
          if (close >= 0) {
            var inner = str.slice(j, close);
            if (allowStatus && n === 1 && isStandaloneStatusToken(inner)) {
              var chipIdx = chips.length;
              chips.push(statusChip(normalizeMark(inner.charAt(1)), counter.n++));
              buf += "\u0000CHIP" + chipIdx + "\u0000";
            } else {
              // CommonMark §6.1: strip one matching leading/trailing space
              // if the content is not solely spaces.
              var codeContent = inner;
              if (
                codeContent.length >= 2 &&
                codeContent.charAt(0) === " " &&
                codeContent.charAt(codeContent.length - 1) === " " &&
                /[^ ]/.test(codeContent)
              ) {
                codeContent = codeContent.slice(1, -1);
              }
              var codeIdx = codes.length;
              codes.push("<code>" + esc(codeContent) + "</code>");
              buf += "\u0000CODE" + codeIdx + "\u0000";
            }
            i = close + n;
          } else {
            buf += esc(str.slice(i, j));
            i = j;
          }
          continue;
        }
        if (
          allowStatus &&
          ch === "[" &&
          i + 2 < len &&
          isStatusMark(str.charAt(i + 1)) &&
          str.charAt(i + 2) === "]"
        ) {
          var plainChipIdx = chips.length;
          chips.push(statusChip(normalizeMark(str.charAt(i + 1)), counter.n++));
          buf += "\u0000CHIP" + plainChipIdx + "\u0000";
          i += 3;
          continue;
        }
        buf += esc(ch);
        i++;
      }

      var links = [];
      buf = buf.replace(
        /\[([^\]]+)\]\(((?:https?:\/\/|mailto:|\/|\.\.?\/|#)[^)\s]+)\)/g,
        function (_, label, href) {
          var idx = links.length;
          var ext = /^https?:\/\//.test(href)
            ? ' rel="noopener noreferrer" target="_blank"'
            : "";
          links.push(
            '<a href="' + href + '"' + ext + ">" + formatEmphasis(label) + "</a>"
          );
          return "\u0000LINK" + idx + "\u0000";
        }
      );
      buf = formatEmphasis(buf);
      buf = buf.replace(/\u0000LINK(\d+)\u0000/g, function (_, idx) {
        return links[Number(idx)];
      });
      buf = buf.replace(/\u0000CODE(\d+)\u0000/g, function (_, idx) {
        return codes[Number(idx)];
      });
      buf = buf.replace(/\u0000CHIP(\d+)\u0000/g, function (_, idx) {
        return chips[Number(idx)];
      });
      return buf;
    }
  }
