/* ManagerAgent · 零依赖 Markdown + LaTeX(MathML) 渲染器
 * 无外部 CDN、无网络请求；所有输入先转义再组装，链接仅允许 http/https。
 */
(function (global) {
  "use strict";

  function esc(s) {
    return String(s == null ? "" : s)
      .replace(/&/g, "&amp;").replace(/</g, "&lt;").replace(/>/g, "&gt;")
      .replace(/"/g, "&quot;").replace(/'/g, "&#39;");
  }

  var GREEK = {
    alpha:"α", beta:"β", gamma:"γ", delta:"δ", epsilon:"ε", varepsilon:"ε",
    zeta:"ζ", eta:"η", theta:"θ", vartheta:"ϑ", iota:"ι", kappa:"κ",
    lambda:"λ", mu:"μ", nu:"ν", xi:"ξ", pi:"π", varpi:"ϖ", rho:"ρ",
    sigma:"σ", tau:"τ", upsilon:"υ", phi:"φ", varphi:"ϕ", chi:"χ", ell:"ℓ",
    psi:"ψ", omega:"ω", Gamma:"Γ", Delta:"Δ", Theta:"Θ", Lambda:"Λ",
    Xi:"Ξ", Pi:"Π", Sigma:"Σ", Phi:"Φ", Psi:"Ψ", Omega:"Ω"
  };
  var OPS = {
    sum:"∑", prod:"∏", int:"∫", iint:"∬", lim:"lim", inf:"inf", sup:"sup",
    cdot:"·", times:"×", div:"÷", pm:"±", mp:"∓", le:"≤", leq:"≤", ge:"≥",
    geq:"≥", ne:"≠", neq:"≠", approx:"≈", equiv:"≡", sim:"∼", propto:"∝",
    infty:"∞", partial:"∂", nabla:"∇", forall:"∀", exists:"∃", in:"∈",
    notin:"∉", subset:"⊂", cup:"∪", cap:"∩", to:"→", rightarrow:"→",
    Leftarrow:"⇐", Rightarrow:"⇒", Leftarrow:"⇐", iff:"⇔", ldots:"…", cdots:"⋯",
    angle:"∠", degree:"°", percent:"%", land:"∧", lor:"∨", neg:"¬"
  };
  var FUNCS = { sin:"sin", cos:"cos", tan:"tan", log:"log", ln:"ln", exp:"exp", max:"max", min:"min", arg:"arg", det:"det" };

  function balanced(s, start, open, close) {
    if (s[start] !== open) return -1;
    var depth = 0;
    for (var i = start; i < s.length; i++) {
      if (s[i] === open) depth++;
      else if (s[i] === close) { depth--; if (depth === 0) return i; }
    }
    return -1;
  }

  function atomToML(s) {
    var tokens = [];
    for (var i = 0; i < s.length; ) {
      var c = s[i];
      if (c === "{") {
        var end = balanced(s, i, "{", "}");
        if (end > i) { tokens.push("<mrow>" + atomToML(s.slice(i + 1, end)) + "</mrow>"); i = end + 1; continue; }
      }
      if (c === "\\") {
        var m = /^\\([A-Za-z]+)/.exec(s.slice(i));
        if (!m) {
          var sym = s[i + 1] === "|" ? "‖" : (s[i + 1] || "\\");
          tokens.push("<mo>" + esc(sym) + "</mo>"); i += 2; continue;
        }
        var cmd = m[1], rest = s.slice(i + m[0].length), len = m[0].length;
        if (cmd === "frac" || cmd === "dfrac" || cmd === "tfrac") {
          var a2 = rest.indexOf("{") === 0 ? balanced(rest, 0, "{", "}") : -1;
          var b1 = a2 > 0 ? a2 + 1 : -1;
          var b2 = rest[b1] === "{" ? balanced(rest, b1, "{", "}") : -1;
          if (a2 > 0 && b2 > b1) {
            tokens.push("<mfrac><mrow>" + atomToML(rest.slice(1, a2)) + "</mrow><mrow>" +
                        atomToML(rest.slice(b1 + 1, b2)) + "</mrow></mfrac>");
            i += len + b2 + 1; continue;
          }
        }
        if (cmd === "sqrt") {
          var q2 = rest.indexOf("{") === 0 ? balanced(rest, 0, "{", "}") : -1;
          if (q2 > 0) { tokens.push("<msqrt><mrow>" + atomToML(rest.slice(1, q2)) + "</mrow></msqrt>"); i += len + q2 + 1; continue; }
          var j = 0; while (j < rest.length && /[0-9]/.test(rest[j])) j++;
          tokens.push("<msqrt><mn>" + esc(rest.slice(0, j) || "?") + "</mn></msqrt>"); i += len + j; continue;
        }
        if (cmd === "text" || cmd === "mathrm" || cmd === "operatorname") {
          var t2 = rest.indexOf("{") === 0 ? balanced(rest, 0, "{", "}") : -1;
          if (t2 > 0) { tokens.push("<mtext>" + esc(rest.slice(1, t2)) + "</mtext>"); i += len + t2 + 1; continue; }
        }
        if (cmd === "mathbb" || cmd === "mathcal" || cmd === "mathbf") {
          var u2 = rest.indexOf("{") === 0 ? balanced(rest, 0, "{", "}") : -1;
          if (u2 > 0) { tokens.push("<mi>" + esc(rest.slice(1, u2)) + "</mi>"); i += len + u2 + 1; continue; }
        }
        if (cmd === "left" || cmd === "right" || cmd === "big" || cmd === "Big" || cmd === " " || cmd === "," || cmd === ";") {
          i += len; continue;
        }
        if (GREEK[cmd]) { tokens.push("<mi>" + GREEK[cmd] + "</mi>"); i += len; continue; }
        if (OPS[cmd]) { tokens.push("<mo>" + esc(OPS[cmd]) + "</mo>"); i += len; continue; }
        if (FUNCS[cmd]) { tokens.push("<mi>" + FUNCS[cmd] + "</mi>"); i += len; continue; }
        return null; // 不支持的命令：原样展示，避免渲染错乱
      }
      if (c === "^" || c === "_") {
        var next = s[i + 1] || "", val = null, consumed = 1;
        if (next === "{") {
          var e = balanced(s, i + 1, "{", "}");
          if (e < 0) return null;
          val = atomToML(s.slice(i + 2, e)); consumed = e - i;
        } else if (next === "\\") {
          var cm = /^\\([A-Za-z]+)/.exec(s.slice(i + 1));
          if (cm) { val = atomToML(cm[0]); consumed = 1 + cm[0].length; }
          else { val = "<mi>" + esc(s[i + 2] || "") + "</mi>"; consumed = 3; }
        } else {
          var isLetter = /[A-Za-z]/.test(next);
          val = (isLetter ? "<mi>" : "<mn>") + esc(next) + (isLetter ? "</mi>" : "</mn>");
          consumed = 2;
        }
        if (val === null) return null;
        var base = tokens.length ? tokens.pop() : "<mi>□</mi>";
        var tag = c === "^" ? "msup" : "msub";
        tokens.push("<" + tag + ">" + base + val + "</" + tag + ">");
        i += consumed; continue;
      }
      if (/[0-9]/.test(c)) {
        var num = ""; while (i < s.length && /[0-9.]/.test(s[i])) num += s[i++];
        tokens.push("<mn>" + esc(num) + "</mn>"); continue;
      }
      if (/[A-Za-z]/.test(c)) {
        var word = ""; while (i < s.length && /[A-Za-z]/.test(s[i])) word += s[i++];
        tokens.push("<mi>" + esc(word) + "</mi>"); continue;
      }
      tokens.push("<mo>" + esc(c) + "</mo>"); i++;
    }
    return tokens.join("");
  }

  function texToMathML(tex, display) {
    var inner = atomToML(String(tex || "").trim().replace(/^\$+|\$+$/g, "").trim());
    if (inner === null || !inner) {
      return '<span class="math-raw">' + esc(tex) + "</span>";
    }
    return '<math xmlns="http://www.w3.org/1998/Math/MathML" display="' +
           (display ? "block" : "inline") + '">' + inner + "</math>";
  }

  function inlineFmt(s) {
    var out = esc(s);
    out = out.replace(/\[([^\]]+)\]\((https?:\/\/[^\s)]+)\)/g,
      '<a href="$2" target="_blank" rel="noopener noreferrer">$1</a>');
    out = out.replace(/\*\*([^*]+)\*\*/g, "<strong>$1</strong>");
    out = out.replace(/__([^_]+)__/g, "<strong>$1</strong>");
    out = out.replace(/(^|[^*])\*([^*\n]+)\*/g, "$1<em>$2</em>");
    out = out.replace(/~~([^~]+)~~/g, "<del>$1</del>");
    return out;
  }

  function renderRich(text) {
    var raw = String(text == null ? "" : text).replace(/\r\n?/g, "\n");
    if (!raw.trim()) return "";
    var store = [], idx = 0;
    function hold(html) { var k = "\u0000PH" + (idx++) + "\u0000"; store.push([k, html]); return k; }

    // 1) 代码块
    raw = raw.replace(/```([A-Za-z0-9_+-]*)\n([\s\S]*?)```/g, function (_m, lang, code) {
      return hold('<pre class="md-code"' + (lang ? ' data-lang="' + esc(lang) + '"' : "") +
                  '><code>' + esc(code.replace(/\n$/, "")) + "</code></pre>");
    });
    // 2) 行内代码
    raw = raw.replace(/`([^`\n]+)`/g, function (_m, code) {
      return hold('<code class="md-inline">' + esc(code) + "</code>");
    });
    // 3) 块公式 / 行内公式
    raw = raw.replace(/\$\$([\s\S]+?)\$\$/g, function (_m, tex) {
      return hold('<div class="md-math display">' + texToMathML(tex, true) + "</div>");
    });
    raw = raw.replace(/(^|[^\w\\])\$([^\$\n]{1,400}?)\$(?!\d)/g, function (_m, pre, tex) {
      if (!/[\\^_{}=+\-*/()]/.test(tex)) return _m;
      return pre + hold('<span class="md-math inline">' + texToMathML(tex, false) + "</span>");
    });

    var lines = raw.split("\n"), html = "", i = 0;
    function flushPara(buf) {
      if (!buf.length) return;
      html += "<p>" + inlineFmt(buf.join("<br>")).replace(/<br>/g, "<br>") + "</p>";
    }
    var para = [];
    while (i < lines.length) {
      var line = lines[i], t = line.trim();
      if (!t) { flushPara(para); para = []; i++; continue; }
      if (t.indexOf("\u0000PH") === 0 && t.indexOf("\u0000", 6) === t.length - 1) {
        flushPara(para); para = []; html += t; i++; continue;
      }
      var h = /^(#{1,6})\s+(.*)$/.exec(t);
      if (h) { flushPara(para); para = []; var lv = h[1].length; html += "<h" + lv + ">" + inlineFmt(h[2]) + "</h" + lv + ">"; i++; continue; }
      if (/^(-{3,}|\*{3,}|_{3,})$/.test(t)) { flushPara(para); para = []; html += "<hr>"; i++; continue; }
      if (/^>\s?/.test(t)) {
        flushPara(para); para = [];
        var q = [];
        while (i < lines.length && /^>\s?/.test(lines[i].trim())) { q.push(lines[i].trim().replace(/^>\s?/, "")); i++; }
        html += "<blockquote>" + inlineFmt(q.join("<br>")) + "</blockquote>"; continue;
      }
      if (/^\|\s?.*\|\s?$/.test(t) && i + 1 < lines.length && /^\|[\s:|-]+\|$/.test(lines[i + 1].trim())) {
        flushPara(para); para = [];
        function cells(row) { return row.trim().replace(/^\||\|$/g, "").split("|").map(function (x) { return x.trim(); }); }
        var head = cells(t);
        i += 2;
        var body = [];
        while (i < lines.length && /^\|\s?.*\|\s?$/.test(lines[i].trim())) { body.push(cells(lines[i])); i++; }
        html += "<table><thead><tr>" + head.map(function (c) { return "<th>" + inlineFmt(c) + "</th>"; }).join("") +
                "</tr></thead><tbody>" + body.map(function (r) {
                  return "<tr>" + r.map(function (c) { return "<td>" + inlineFmt(c) + "</td>"; }).join("") + "</tr>";
                }).join("") + "</tbody></table>";
        continue;
      }
      var ul = /^[-*+]\s+(.*)$/.exec(t);
      if (ul) {
        flushPara(para); para = [];
        var items = [];
        while (i < lines.length) {
          var m = /^\s*[-*+]\s+(.*)$/.exec(lines[i]);
          if (!m) break;
          items.push("<li>" + inlineFmt(m[1]) + "</li>"); i++;
        }
        html += "<ul>" + items.join("") + "</ul>"; continue;
      }
      var ol = /^\d+[.)]\s+(.*)$/.exec(t);
      if (ol) {
        flushPara(para); para = [];
        var oitems = [];
        while (i < lines.length) {
          var m2 = /^\s*\d+[.)]\s+(.*)$/.exec(lines[i]);
          if (!m2) break;
          oitems.push("<li>" + inlineFmt(m2[1]) + "</li>"); i++;
        }
        html += "<ol>" + oitems.join("") + "</ol>"; continue;
      }
      para.push(line);
      i++;
    }
    flushPara(para);
    for (var k = 0; k < store.length; k++) html = html.split(store[k][0]).join(store[k][1]);
    return html;
  }

  global.renderRich = renderRich;
  global.renderTex = texToMathML;
})(window);
