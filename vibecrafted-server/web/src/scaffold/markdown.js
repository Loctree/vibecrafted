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
    var i = 0;
    var len = line.length;
    while (i < len && line.charAt(i) === " " && i < 4) {
      i++;
    }
    if (i > 3 || i >= len) return null;
    var ch = line.charAt(i);
    if (ch !== "`" && ch !== "~") return null;
    var count = 0;
    while (i + count < len && line.charAt(i + count) === ch) {
      count++;
    }
    if (count < 3) return null;
    var rest = line.slice(i + count);
    // CommonMark §4.5: backtick fence info string cannot contain backticks.
    if (ch === "`" && rest.indexOf("`") >= 0) return null;
    return { char: ch, len: count, lang: rest.trim() };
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

  function createLineLinkCache(lineLen) {
    return {
      limit: lineLen,
      bracketScanEnd: 0,
      closeForOpen: Object.create(null),
      noParenFrom: lineLen + 1,
      badHrefStart: -1,
      badHrefEnd: -1,
      noBacktickFrom: Object.create(null),
      noInlineCommentCloseFrom: lineLen + 1,
    };
  }

  // Find a closing backtick run of exact length `n` (not adjacent to "`") on
  // the same line so mdToHtml (line-scoped inline()), scanStatusMatches, and
  // Rust stay in exact parity.
  function findClosingBackticks(str, from, n, limit, cache) {
    var len = limit !== undefined ? limit : str.length;
    var useCache = cache !== undefined && cache !== null && len === cache.limit;
    if (
      useCache &&
      cache.noBacktickFrom[n] !== undefined &&
      from >= cache.noBacktickFrom[n]
    ) {
      return -1;
    }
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
    if (
      useCache &&
      (cache.noBacktickFrom[n] === undefined || from < cache.noBacktickFrom[n])
    ) {
      cache.noBacktickFrom[n] = from;
    }
    return -1;
  }

  function isLinkWhitespaceAt(str, pos) {
    var code = str.charCodeAt(pos);
    return (
      code === 0x20 ||
      code === 0x09 ||
      code === 0x0a ||
      code === 0x0b ||
      code === 0x0c ||
      code === 0x0d ||
      code === 0x00a0 ||
      code === 0x2028 ||
      code === 0x2029
    );
  }

  function matchSafeHrefPrefix(str, pos, end) {
    var rem = end - pos;
    if (rem >= 8 && str.slice(pos, pos + 8) === "https://") return 8;
    if (rem >= 7 && str.slice(pos, pos + 7) === "http://") return 7;
    if (rem >= 7 && str.slice(pos, pos + 7) === "mailto:") return 7;
    if (rem >= 3 && str.slice(pos, pos + 3) === "../") return 3;
    if (rem >= 2 && str.slice(pos, pos + 2) === "./") return 2;
    if (rem >= 1) {
      var c = str.charAt(pos);
      if (c === "/" || c === "#") return 1;
    }
    return 0;
  }

  // Deterministic inline Markdown link matcher shared with Rust:
  // [label](href) on one line with non-empty label (allowing inline backtick
  // code spans and skipping escaped characters) and safe href prefix without
  // whitespace or ")".
  function matchInlineLink(str, start, end, cache) {
    if (start >= end || str.charAt(start) !== "[") return null;
    var useCache = cache !== undefined && cache !== null && end === cache.limit;
    var labelEnd = -1;
    if (useCache) {
      if (start >= cache.bracketScanEnd) {
        var stack = [];
        var k = start;
        while (k < end) {
          var ch = str.charAt(k);
          if (ch === "\n") break;
          if (ch === "\\" && k + 1 < end && str.charAt(k + 1) !== "\n") {
            k += 2;
            continue;
          }
          if (ch === "`") {
            var j = k;
            while (j < end && str.charAt(j) === "`") j++;
            var n = j - k;
            var close = findClosingBackticks(str, j, n, end, cache);
            k = close >= 0 ? close + n : j;
            continue;
          }
          if (ch === "<" && k + 3 < end && str.slice(k, k + 4) === "<!--") {
            if (k + 4 >= cache.noInlineCommentCloseFrom) {
              k += 4;
              continue;
            }
            var cClose = str.indexOf("-->", k + 4);
            if (cClose >= 0 && cClose + 3 <= end) {
              if (str.slice(k + 4, cClose).indexOf("\n") < 0) {
                k = cClose + 3;
                continue;
              }
            } else {
              var cNl = str.indexOf("\n", k + 4);
              if (
                (cNl < 0 || cNl >= end) &&
                k + 4 < cache.noInlineCommentCloseFrom
              ) {
                cache.noInlineCommentCloseFrom = k + 4;
              }
            }
            k += 4;
            continue;
          }
          if (ch === "[") {
            stack.push(k);
            k++;
            continue;
          }
          if (ch === "]") {
            if (stack.length > 0) {
              var openIdx = stack.pop();
              cache.closeForOpen[openIdx] = k;
              if (stack.length === 0) {
                cache.bracketScanEnd = k + 1;
                break;
              }
            }
            k++;
            continue;
          }
          k++;
        }
        if (stack.length > 0 || cache.bracketScanEnd <= start) {
          cache.bracketScanEnd = end;
        }
      }
      var cachedEnd = cache.closeForOpen[start];
      if (cachedEnd === undefined) return null;
      labelEnd = cachedEnd;
    } else {
      var uk = start + 1;
      var depth = 1;
      while (uk < end) {
        var uch = str.charAt(uk);
        if (uch === "\n") return null;
        if (uch === "\\" && uk + 1 < end && str.charAt(uk + 1) !== "\n") {
          uk += 2;
          continue;
        }
        if (uch === "`") {
          var uj = uk;
          while (uj < end && str.charAt(uj) === "`") uj++;
          var un = uj - uk;
          var uclose = findClosingBackticks(str, uj, un, end);
          uk = uclose >= 0 ? uclose + un : uj;
          continue;
        }
        if (uch === "<" && uk + 3 < end && str.slice(uk, uk + 4) === "<!--") {
          var ucClose = str.indexOf("-->", uk + 4);
          if (
            ucClose >= 0 &&
            ucClose + 3 <= end &&
            str.slice(uk + 4, ucClose).indexOf("\n") < 0
          ) {
            uk = ucClose + 3;
            continue;
          }
          uk += 4;
          continue;
        }
        if (uch === "[") {
          depth += 1;
          uk++;
          continue;
        }
        if (uch === "]") {
          depth -= 1;
          if (depth === 0) {
            labelEnd = uk;
            break;
          }
          uk++;
          continue;
        }
        uk++;
      }
      if (depth !== 0) return null;
    }
    if (labelEnd < 0 || labelEnd === start + 1) return null;
    if (labelEnd + 1 >= end || str.charAt(labelEnd + 1) !== "(") return null;
    var hrefStart = labelEnd + 2;
    if (useCache) {
      if (hrefStart >= cache.noParenFrom) return null;
      if (
        cache.badHrefStart >= 0 &&
        hrefStart >= cache.badHrefStart &&
        hrefStart <= cache.badHrefEnd
      ) {
        return null;
      }
    }
    var prefixLen = matchSafeHrefPrefix(str, hrefStart, end);
    if (prefixLen === 0) return null;
    var allowBare =
      (prefixLen === 1 && str.charAt(hrefStart) === "/") ||
      prefixLen === 2 ||
      prefixLen === 3;
    var minHrefLen = allowBare ? prefixLen : prefixLen + 1;
    var p = hrefStart;
    while (p < end) {
      if (str.charAt(p) === ")") break;
      if (isLinkWhitespaceAt(str, p)) {
        if (useCache) {
          cache.badHrefStart = hrefStart;
          cache.badHrefEnd = p;
        }
        return null;
      }
      p++;
    }
    if (p >= end) {
      if (useCache && hrefStart < cache.noParenFrom) {
        cache.noParenFrom = hrefStart;
      }
      return null;
    }
    if (str.charAt(p) !== ")" || p - hrefStart < minHrefLen) {
      return null;
    }
    return {
      labelStart: start + 1,
      labelEnd: labelEnd,
      hrefStart: hrefStart,
      hrefEnd: p,
      end: p + 1,
    };
  }

  function parseSentinelAt(str, pos, prefix, endChar) {
    if (pos >= str.length || str.charCodeAt(pos) !== prefix.charCodeAt(0)) {
      return null;
    }
    if (str.slice(pos, pos + prefix.length) !== prefix) return null;
    var colonPos = pos + prefix.length;
    if (colonPos >= str.length || str.charAt(colonPos) !== ":") return null;
    var end = str.indexOf(endChar, colonPos + 1);
    if (end < 0) return null;
    var parts = str.slice(colonPos + 1, end).split(":");
    if (parts.length !== 3) return null;
    if (!/^\d+$/.test(parts[0])) return null;
    if (parts[1].length !== 1 || !isStatusMark(parts[1])) return null;
    if (parts[2] !== "0" && parts[2] !== "1") return null;
    return {
      occ: Number(parts[0]),
      mark: parts[1],
      backticked: parts[2] === "1",
      end: end + 1,
    };
  }

  // Unified single-pass status token scanner shared by findStatusMatches,
  // replaceStatusOcc, mdToHtml, and Rust scan_markdown_status_tokens.
  // Skips closed leading YAML frontmatter, fenced code blocks, opaque inline
  // code spans, closed HTML comments outside code, and safe inline links.
  function scanStatusMatches(src) {
    var text = String(src || "");
    var spans = getLineSpans(text);
    var fmClose = findFrontmatterSpanEnd(text, spans);
    var bodyStartIdx = fmClose >= 0 ? fmClose + 1 : 0;

    var hits = [];
    var openFence = null;
    var inComment = false;
    var noMoreCommentClose = false;

    for (var li = bodyStartIdx; li < spans.length; li++) {
      var sp = spans[li];
      var line = text.slice(sp.start, sp.contentEnd);
      if (openFence !== null) {
        if (isFenceClose(line, openFence)) openFence = null;
        continue;
      }

      var col = 0;
      var lineLen = line.length;
      if (inComment) {
        var endOnLine = line.indexOf("-->", 0);
        if (endOnLine < 0) continue;
        inComment = false;
        col = endOnLine + 3;
      } else {
        var maybeOpen = matchFenceOpen(line);
        if (maybeOpen !== null) {
          openFence = maybeOpen;
          continue;
        }
      }

      var lineCache = null;
      while (col < lineLen) {
        var ch = line.charAt(col);
        if (ch === "`") {
          if (lineCache === null) lineCache = createLineLinkCache(lineLen);
          var j = col;
          while (j < lineLen && line.charAt(j) === "`") j++;
          var n = j - col;
          var close = findClosingBackticks(line, j, n, lineLen, lineCache);
          if (close >= 0) {
            var inner = line.slice(j, close);
            if (n === 1 && isStandaloneStatusToken(inner)) {
              hits.push({
                index: sp.start + col,
                length: close + 1 - col,
                mark: normalizeMark(inner.charAt(1)),
                raw: line.slice(col, close + 1),
                backticked: true,
              });
            }
            col = close + n;
          } else {
            col = j;
          }
          continue;
        }
        if (ch === "<" && col + 3 < lineLen && line.slice(col, col + 4) === "<!--") {
          if (noMoreCommentClose) {
            col += 4;
            continue;
          }
          var absPos = sp.start + col;
          var commentEndAbs = text.indexOf("-->", absPos + 4);
          if (commentEndAbs < 0) {
            noMoreCommentClose = true;
            col += 4;
            continue;
          }
          if (commentEndAbs + 3 <= sp.contentEnd) {
            col = commentEndAbs + 3 - sp.start;
            continue;
          }
          inComment = true;
          break;
        }
        if (ch === "[") {
          if (lineCache === null) lineCache = createLineLinkCache(lineLen);
          var link = matchInlineLink(line, col, lineLen, lineCache);
          if (link !== null) {
            col = link.end;
            continue;
          }
          if (
            col + 2 < lineLen &&
            isStatusMark(line.charAt(col + 1)) &&
            line.charAt(col + 2) === "]"
          ) {
            hits.push({
              index: sp.start + col,
              length: 3,
              mark: normalizeMark(line.charAt(col + 1)),
              raw: line.slice(col, col + 3),
              backticked: false,
            });
            col += 3;
            continue;
          }
        }
        col++;
      }
    }
    return hits;
  }

  // Exact YAML 1.2 §8.1.2/§8.1.3 block scalar collection, folding, and chomping.
  // Per YAML 1.2 §6.1 / §8.1.1.1, indentation and empty-line separators are
  // ASCII spaces (' ') only — never tabs ('\t').
  function parseYamlBlockScalar(fm, startIdx, keyIndent, style, chomp, indentHint) {
    var rawLines = [];
    var fi = startIdx;
    var explicitIndent = indentHint > 0 ? keyIndent + indentHint : 0;
    while (fi < fm.length) {
      var nextLine = fm[fi];
      if (/^ *$/.test(nextLine)) {
        rawLines.push(nextLine);
        fi++;
        continue;
      }
      var lead = nextLine.match(/^ */)[0].length;
      if (explicitIndent > 0 ? lead < explicitIndent : lead <= keyIndent) {
        break;
      }
      rawLines.push(nextLine);
      fi++;
    }

    var baseIndent = explicitIndent;
    if (!baseIndent) {
      for (var bi = 0; bi < rawLines.length; bi++) {
        if (!/^ *$/.test(rawLines[bi])) {
          baseIndent = rawLines[bi].match(/^ */)[0].length;
          break;
        }
      }
    }

    var stripped = rawLines.map(function (bl) {
      if (/^ *$/.test(bl)) {
        return baseIndent > 0 && bl.length > baseIndent ? bl.slice(baseIndent) : "";
      }
      var leadLen = bl.match(/^ */)[0].length;
      return bl.slice(Math.min(baseIndent, leadLen));
    });

    var lastNonEmpty = -1;
    for (var li = stripped.length - 1; li >= 0; li--) {
      if (stripped[li].length > 0) {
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
    // Single source of truth for status token indexing: derive every button
    // index strictly from scanStatusMatches(text) source spans so screen and
    // disk writes can never diverge.
    var hits = scanStatusMatches(text);
    var sentinelPrefix = "\u0001VCS";
    var sentinelEnd = "\u0002";
    var hitCursor = 0;

    function stripControlSentinels(s) {
      return s.indexOf("\u0001") >= 0 || s.indexOf("\u0002") >= 0
        ? s.replace(/[\u0001\u0002]/g, "")
        : s;
    }

    function emitSegmentWithSentinels(absSegStart, absSegEnd) {
      if (absSegEnd <= absSegStart) return "";
      var outSeg = "";
      var cursor = absSegStart;
      while (hitCursor < hits.length && hits[hitCursor].index < absSegStart) {
        hitCursor++;
      }
      while (hitCursor < hits.length) {
        var h = hits[hitCursor];
        var hEnd = h.index + h.length;
        if (h.index >= absSegEnd || hEnd > absSegEnd) break;
        if (h.index > cursor) {
          outSeg += stripControlSentinels(text.slice(cursor, h.index));
        }
        outSeg +=
          sentinelPrefix +
          ":" +
          hitCursor +
          ":" +
          h.mark +
          ":" +
          (h.backticked ? "1" : "0") +
          sentinelEnd;
        cursor = hEnd;
        hitCursor++;
      }
      if (absSegEnd > cursor) {
        outSeg += stripControlSentinels(text.slice(cursor, absSegEnd));
      }
      return outSeg;
    }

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
        if (!fl.trim().length || /^[ \t]*#/.test(fl)) {
          fi++;
          continue;
        }
        var colon = fl.indexOf(":");
        if (colon < 0) {
          fmEntries.push({ key: null, value: fl.trim() });
          fi++;
          continue;
        }
        var keyIndent = fl.match(/^ */)[0].length;
        var key = fl.slice(0, colon).trim();
        var rawVal = fl.slice(colon + 1).trim();
        var blockMatch = rawVal.match(
          /^([>|])(?:([+-])([1-9])?|([1-9])([+-])?)?(?:[ \t]+#[\s\S]*)?[ \t]*$/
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
              return inline(stripControlSentinels(vl), true);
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
            esc(stripControlSentinels(entry.key)) +
            '</span><span class="md-fm-val">' +
            valHtml +
            "</span></div>"
          );
        })
        .join("");
      out.push('<section class="md-frontmatter">' + rows + "</section>");
    }

    // Partition body lines strictly on ORIGINAL `text` using the exact same
    // unified single-pass fence + HTML comment state machine as
    // scanStatusMatches and Rust. Sentinels are spliced ONLY when emitting
    // non-comment plain segments, stripping all literal \u0001/\u0002 so
    // fences are never altered and comment stripping can never forge a sentinel.
    var bodySpans = getLineSpans(text);
    var chunks = [];
    var textLines = [];
    var curLineOut = "";
    var openFence = null;
    var fenceBody = [];
    var inComment = false;
    var noMoreCommentClose = false;
    for (var bi = bodyStartLine; bi < bodySpans.length; bi++) {
      var bsp = bodySpans[bi];
      var curLine = text.slice(bsp.start, bsp.contentEnd);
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

      var col = 0;
      var lineLen = curLine.length;
      if (inComment) {
        var endOnLine = curLine.indexOf("-->", 0);
        if (endOnLine < 0) continue;
        inComment = false;
        col = endOnLine + 3;
      } else {
        var opened = matchFenceOpen(curLine);
        if (opened !== null) {
          if (curLineOut.length) {
            textLines.push(curLineOut);
            curLineOut = "";
          }
          if (textLines.length) {
            chunks.push({ type: "text", lines: textLines });
            textLines = [];
          }
          openFence = opened;
          fenceBody = [];
          continue;
        }
      }

      var segStart = col;
      var bodyLineCache = null;
      while (col < lineLen) {
        var cch = curLine.charAt(col);
        if (cch === "`") {
          if (bodyLineCache === null) {
            bodyLineCache = createLineLinkCache(lineLen);
          }
          var cj = col;
          while (cj < lineLen && curLine.charAt(cj) === "`") cj++;
          var cn = cj - col;
          var cclose = findClosingBackticks(
            curLine,
            cj,
            cn,
            lineLen,
            bodyLineCache
          );
          col = cclose >= 0 ? cclose + cn : cj;
          continue;
        }
        if (
          cch === "<" &&
          col + 3 < lineLen &&
          curLine.slice(col, col + 4) === "<!--"
        ) {
          if (noMoreCommentClose) {
            col += 4;
            continue;
          }
          var absPos = bsp.start + col;
          var commentEndAbs = text.indexOf("-->", absPos + 4);
          if (commentEndAbs < 0) {
            noMoreCommentClose = true;
            col += 4;
            continue;
          }
          if (col > segStart) {
            curLineOut += emitSegmentWithSentinels(
              bsp.start + segStart,
              bsp.start + col
            );
          }
          if (commentEndAbs + 3 <= bsp.contentEnd) {
            col = commentEndAbs + 3 - bsp.start;
            segStart = col;
            continue;
          }
          inComment = true;
          segStart = lineLen;
          col = lineLen;
          break;
        }
        if (cch === "[") {
          if (bodyLineCache === null) {
            bodyLineCache = createLineLinkCache(lineLen);
          }
          var linkSkip = matchInlineLink(curLine, col, lineLen, bodyLineCache);
          if (linkSkip !== null) {
            col = linkSkip.end;
            continue;
          }
        }
        col++;
      }
      if (col > segStart) {
        curLineOut += emitSegmentWithSentinels(
          bsp.start + segStart,
          bsp.start + col
        );
      }
      if (!inComment) {
        textLines.push(curLineOut);
        curLineOut = "";
      }
    }
    if (openFence !== null) {
      chunks.push({
        type: "fence",
        lang: openFence.lang,
        body: fenceBody.join("\n"),
      });
    } else {
      if (curLineOut.length) textLines.push(curLineOut);
      if (textLines.length) chunks.push({ type: "text", lines: textLines });
    }

    function isTableSep(line) {
      return (
        /^[ \t]*\|?[ \t:|-]+\|[ \t|:|-]+\|?[ \t]*$/.test(line) &&
        /\|/.test(line) &&
        /-/.test(line)
      );
    }
    function isTableRow(line) {
      return /\|/.test(line) && !isTableSep(line);
    }
    // GFM §4.10 table row splitter: respects inline backtick code spans (with
    // exact run length on the same line), unescapes \| -> | inside and outside
    // code spans, and strips only an unescaped trailing pipe.
    function splitRow(line) {
      var s = line.trim();
      var start = s.charAt(0) === "|" ? 1 : 0;
      var end = s.length;
      if (end > start && s.charAt(end - 1) === "|") {
        var bs = 0;
        var p = end - 2;
        while (p >= start && s.charAt(p) === "\\") {
          bs++;
          p--;
        }
        if (bs % 2 === 0) {
          end--;
        }
      }
      var cells = [];
      var cur = "";
      var ri = start;
      while (ri < end) {
        var rch = s.charAt(ri);
        if (rch === "`") {
          var rj = ri;
          while (rj < end && s.charAt(rj) === "`") rj++;
          var rn = rj - ri;
          var rclose = findClosingBackticks(s, rj, rn, end);
          if (rclose >= 0) {
            cur += s.slice(ri, rj);
            var rk = rj;
            while (rk < rclose) {
              if (
                s.charAt(rk) === "\\" &&
                rk + 1 < rclose &&
                s.charAt(rk + 1) === "|"
              ) {
                cur += "|";
                rk += 2;
              } else {
                cur += s.charAt(rk);
                rk++;
              }
            }
            cur += s.slice(rclose, rclose + rn);
            ri = rclose + rn;
            continue;
          }
          cur += s.slice(ri, rj);
          ri = rj;
          continue;
        }
        if (rch === "\\" && ri + 1 < end && s.charAt(ri + 1) === "|") {
          cur += "|";
          ri += 2;
          continue;
        }
        if (rch === "|") {
          cells.push(cur.trim());
          cur = "";
          ri++;
          continue;
        }
        cur += rch;
        ri++;
      }
      cells.push(cur.trim());
      return cells;
    }

    function isBlockStart(allChunkLines, idx) {
      var l = allChunkLines[idx];
      return (
        /^[ \t]*$/.test(l) ||
        /^(#{1,6})[ \t]+([\s\S]*)$/.test(l) ||
        /^>[ \t]?/.test(l) ||
        /^[ \t]*([-*+]|\d+\.)[ \t]+/.test(l) ||
        /^(-{3,}|\*{3,}|_{3,})[ \t]*$/.test(l) ||
        (isTableRow(l) &&
          idx + 1 < allChunkLines.length &&
          isTableSep(allChunkLines[idx + 1]))
      );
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

      var lines = chunk.lines;
      var i = 0;
      while (i < lines.length) {
        var line = lines[i];
        if (/^[ \t]*$/.test(line)) {
          i++;
          continue;
        }
        var h = line.match(/^(#{1,6})[ \t]+([\s\S]*)$/);
        if (h) {
          var lvl = h[1].length;
          out.push(
            "<h" + lvl + ">" + inline(h[2], true) + "</h" + lvl + ">"
          );
          i++;
          continue;
        }
        if (/^(-{3,}|\*{3,}|_{3,})[ \t]*$/.test(line)) {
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
                return "<th>" + inline(c, true) + "</th>";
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
                      return "<td>" + inline(c, true) + "</td>";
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
        if (/^>[ \t]?/.test(line)) {
          var q = [];
          while (i < lines.length && /^>[ \t]?/.test(lines[i])) {
            q.push(lines[i].replace(/^>[ \t]?/, ""));
            i++;
          }
          // Preserve newlines inside quotes as <br>, never flatten to one line.
          out.push(
            "<blockquote>" +
              q
                .map(function (ql) {
                  return inline(ql, true);
                })
                .join("<br>") +
              "</blockquote>"
          );
          continue;
        }
        if (/^[ \t]*([-*+]|\d+\.)[ \t]+/.test(line)) {
          var ordered = /^[ \t]*\d+\.[ \t]+/.test(line);
          var tag = ordered ? "ol" : "ul";
          var items = [];
          while (i < lines.length && /^[ \t]*([-*+]|\d+\.)[ \t]+/.test(lines[i])) {
            var rawItem = lines[i];
            var bulletMatch = rawItem.match(/^[ \t]*[-*+][ \t]+/);
            var matchedTask = false;
            if (bulletMatch) {
              var afterBullet = rawItem.slice(bulletMatch[0].length);
              var parsedSent = parseSentinelAt(
                afterBullet,
                0,
                sentinelPrefix,
                sentinelEnd
              );
              if (
                parsedSent !== null &&
                !parsedSent.backticked &&
                parsedSent.end < afterBullet.length &&
                (afterBullet.charAt(parsedSent.end) === " " ||
                  afterBullet.charAt(parsedSent.end) === "\t")
              ) {
                var restStart = parsedSent.end;
                while (
                  restStart < afterBullet.length &&
                  (afterBullet.charAt(restStart) === " " ||
                    afterBullet.charAt(restStart) === "\t")
                ) {
                  restStart++;
                }
                var mark = parsedSent.mark;
                var chip = statusChip(mark, parsedSent.occ);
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
                    inline(afterBullet.slice(restStart), true) +
                    "</li>"
                );
                matchedTask = true;
              }
            }
            if (!matchedTask) {
              items.push(
                "<li>" +
                  inline(
                    rawItem.replace(/^[ \t]*([-*+]|\d+\.)[ \t]+/, ""),
                    true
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
        // Paragraph: keep line breaks as <br>; para.length === 0 guarantees progress.
        var para = [];
        while (
          i < lines.length &&
          (para.length === 0 || !isBlockStart(lines, i))
        ) {
          para.push(lines[i]);
          i++;
        }
        out.push(
          "<p>" +
            para
              .map(function (pl) {
                return inline(pl, true);
              })
              .join("<br>") +
            "</p>"
        );
      }
    }
    return out.join("\n");

    function inline(s, allowLinks) {
      var str = String(s);
      var canLink = allowLinks !== false;
      var codes = [];
      var chips = [];
      var links = [];
      var buf = "";
      var i = 0;
      var len = str.length;
      var inlineCache = null;
      while (i < len) {
        var sent = parseSentinelAt(str, i, sentinelPrefix, sentinelEnd);
        if (sent !== null) {
          var chipIdx = chips.length;
          chips.push(statusChip(sent.mark, sent.occ));
          buf += "\u0000CHIP" + chipIdx + "\u0000";
          i = sent.end;
          continue;
        }
        var ch = str.charAt(i);
        if (ch === "`") {
          if (inlineCache === null) inlineCache = createLineLinkCache(len);
          var j = i;
          while (j < len && str.charAt(j) === "`") j++;
          var n = j - i;
          var close = findClosingBackticks(str, j, n, len, inlineCache);
          if (close >= 0) {
            var inner = str.slice(j, close);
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
            i = close + n;
          } else {
            buf += esc(str.slice(i, j));
            i = j;
          }
          continue;
        }
        if (canLink && ch === "[") {
          if (inlineCache === null) inlineCache = createLineLinkCache(len);
          var link = matchInlineLink(str, i, len, inlineCache);
          if (
            link !== null &&
            (!sentinelPrefix ||
              str.slice(link.labelStart, link.end).indexOf(sentinelPrefix) < 0)
          ) {
            var labelRaw = str.slice(link.labelStart, link.labelEnd);
            var hrefRaw = str.slice(link.hrefStart, link.hrefEnd);
            var ext =
              hrefRaw.indexOf("https://") === 0 ||
              hrefRaw.indexOf("http://") === 0
                ? ' rel="noopener noreferrer" target="_blank"'
                : "";
            var linkIdx = links.length;
            links.push(
              '<a href="' +
                esc(hrefRaw) +
                '"' +
                ext +
                ">" +
                inline(labelRaw, false) +
                "</a>"
            );
            buf += "\u0000LINK" + linkIdx + "\u0000";
            i = link.end;
            continue;
          }
        }
        buf += esc(ch);
        i++;
      }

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
