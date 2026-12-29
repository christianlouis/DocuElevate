// A letter after DIN 5008, form B. app/services/letter_layout.py passes the letter as JSON.
// Its words are only ever data: nothing of it is evaluated, no file is read and no package is loaded.
#let letter = json(bytes(sys.inputs.letter))
#let look = letter.look
#let accent = rgb(look.colour)
#let grey = rgb("#4a575c")
#let left-edge = 25mm
#let top-edge = 27mm
#let head-font = (look.font.at("head", default: look.font.text), look.font.text, "Source Sans 3", "DejaVu Sans")

#set document(title: letter.title, author: letter.sender.name, date: datetime(..letter.day))
#set text(font: (look.font.text, "Source Sans 3", "DejaVu Sans"), size: look.font.size * 1pt, lang: "de", hyphenate: true)
#set par(justify: look.justify, leading: 0.65em, spacing: 1.15em)

// Words and gaps; a gap is marked, it only appears in a preview.
#let words(parts) = parts.map(((value, gap)) => if gap {
  box(fill: rgb("#ffdf85"), stroke: (paint: rgb("#9a6400"), thickness: 0.5pt, dash: "dashed"),
    radius: 1pt, outset: (y: 2pt), inset: (x: 2pt), text(fill: rgb("#4d2f00"), value))
} else { value }).join()

// One line that gets smaller letters instead of leaving its place. The caller knows the word of the panic.
#let fit(width, size, body) = context {
  let needed = measure(text(size: size, body)).width
  let shown = if needed > width { size * (width / needed) * 0.99 } else { size }
  if shown < 5.5pt { panic("address_long") }
  text(size: shown, body)
}

#set page(
  paper: "a4", margin: (left: left-edge, right: 20mm, top: top-edge, bottom: 27mm),
  // Fold marks at 105 and 210 mm, the hole mark in the middle.
  background: for (y, length) in ((105mm, 4mm), (148.5mm, 6mm), (210mm, 4mm)) {
    place(top + left, dx: 5mm, dy: y, line(length: length, stroke: 0.4pt + rgb("#777777")))
  },
  header: context if here().page() > 1 {
    set text(8.5pt, fill: grey)
    set par(justify: false)
    grid(columns: (1fr, auto), column-gutter: 5mm, letter.running, letter.date)
    v(-2mm)
    line(length: 100%, stroke: 0.4pt + rgb("#9fb0b4"))
  },
  footer: context {
    set text(8.5pt, fill: grey)
    if counter(page).final().at(0) > 1 { align(center)[Seite #here().page() von #counter(page).final().at(0)] }
  },
)

#let at(x, y, width, body) = place(top + left, dx: x - left-edge, dy: y - top-edge, block(width: width, body))

// Letterheads. Everything stays above 45 mm, where the field of the address begins, and inside the printable area.
// Below the name stands what the person writes as, for example an office.
#let name(width, size, extra: grey, ..style) = if letter.sender.extra == "" {
  fit(width, size, text(font: head-font, weight: 600, ..style, letter.sender.name))
} else {
  stack(spacing: 1.7mm, fit(width, size, text(font: head-font, weight: 600, ..style, letter.sender.name)),
    fit(width, 9.5pt, text(fill: extra, letter.sender.extra)))
}
#let address(width, size: 8.5pt, fill: grey) = fit(width, size, text(fill: fill, words(letter.sender.address)))
#let stacked = letter.sender.stacked.map(one => fit(80mm, 9pt, text(fill: grey, words(one))))
#let rule(width: 100%, stroke) = line(length: width, stroke: stroke + accent)
#let heads = (
  line: () => at(left-edge, 16mm, 165mm, {
    grid(columns: (1fr, auto), column-gutter: 6mm, align: bottom, name(95mm, 17pt, fill: accent), address(64mm))
    v(-1mm)
    rule(0.9pt)
  }),
  centre: () => at(left-edge, 13mm, 165mm, align(center, {
    name(165mm, 17pt, fill: accent, weight: 400, tracking: 1.2pt)
    v(-3mm)
    address(165mm, size: 9pt)
    v(-1.5mm)
    rule(0.5pt)
  })),
  right: () => at(110mm, 14mm, 80mm, align(right, {
    name(80mm, 16pt, fill: accent)
    v(-2.5mm)
    stack(spacing: 1.6mm, ..stacked)
  })),
  band: () => at(20mm, 12mm, 170mm, block(width: 100%, height: 17mm, fill: accent, radius: 1.5mm, inset: (x: 5mm),
    align(horizon, grid(columns: (1fr, auto), column-gutter: 6mm, align: horizon,
      name(90mm, 17pt, extra: white, fill: white), address(64mm, fill: white))))),
  stripe: () => {
    at(20mm, 13mm, 1.6mm, rect(width: 1.6mm, height: 22mm, fill: accent))
    at(left-edge, 14mm, 100mm, {
      name(100mm, 18pt, fill: accent)
      v(-2.5mm)
      stack(spacing: 1.6mm, ..stacked)
    })
  },
  monogram: () => {
    at(left-edge, 13mm, 17mm, circle(radius: 8mm, fill: accent, align(center + horizon,
      text(font: head-font, size: 15pt, weight: 600, fill: white, letter.sender.initials))))
    at(left-edge + 21mm, 15.5mm, 140mm, {
      name(140mm, 16pt)
      v(-2.5mm)
      address(140mm, size: 9pt)
    })
  },
  rules: () => at(left-edge, 13mm, 165mm, align(center, {
    rule(1.4pt)
    v(-3.4mm)
    rule(0.4pt)
    v(-1.5mm)
    name(165mm, 16pt, fill: accent, weight: 400, tracking: 2pt)
    v(-3mm)
    address(165mm, size: 9pt)
    v(-1.5mm)
    rule(0.4pt)
  })),
  plain: () => at(left-edge, 17mm, 165mm, {
    name(165mm, 13pt, fill: accent)
    v(-2.8mm)
    address(165mm, size: 9pt)
  }),
  foot: () => {
    at(left-edge, 17mm, 165mm, name(165mm, 19pt, fill: accent))
    at(left-edge, 279mm, 165mm, {
      rule(0.6pt)
      v(-2.4mm)
      grid(columns: (1fr, auto), column-gutter: 6mm,
        fit(90mm, 8.5pt, text(fill: accent, weight: 600, letter.sender.name)), address(68mm))
    })
  },
  corner: () => {
    at(20mm, 12mm, 22mm, { rect(width: 22mm, height: 1.6mm, fill: accent) })
    at(left-edge, 18mm, 90mm, name(90mm, 20pt))
    at(125mm, 18.5mm, 65mm, stack(spacing: 1.6mm, ..stacked))
  },
)
#(heads.at(look.layout))()

// The window of the envelope, see WINDOW_MM
#at(left-edge, 57mm, 80mm, fit(80mm, 7pt, text(fill: grey, letter.sender.line)))
#for (index, one) in letter.recipient.enumerate() {
  at(left-edge, 63.5mm + index * 5mm, 80mm, fit(80mm, 10.5pt, words(one)))
}

// Date and reference numbers: beside the address, or in one row above the subject
#if look.info == "line" {
  at(left-edge, 93mm, 165mm, {
    set par(justify: false)
    grid(columns: letter.facts.map(_ => 1fr), column-gutter: 4mm, row-gutter: 1.4mm,
      ..letter.facts.map(((label, _)) => text(8pt, fill: grey, label)),
      ..letter.facts.map(((_, value)) => text(9.5pt, hyphenate: false, value)))
  })
} else {
  at(125mm, 57mm, 65mm, {
    set par(justify: false)
    grid(columns: (22mm, 1fr), row-gutter: 2.2mm,
      ..letter.facts.map(((label, value)) => (text(8.5pt, fill: grey, label), text(9.5pt, hyphenate: false, value))).flatten())
  })
}

#v((if look.info == "line" { 108mm } else { 103mm }) - top-edge)
#block(text(font: head-font, weight: 600, size: 1.12em, fill: accent, hyphenate: false,
  par(justify: false, words(letter.subject))))
#if letter.capacity != "" { block(above: 2.5mm, text(hyphenate: false, par(justify: false, letter.capacity))) }
#v(3mm)

// Bold and slanted. The free fonts have no slanted cut, so each word is tilted; lines still break between the words.
#let run((value, gap, style)) = {
  let shown = if style.contains("i") and not gap {
    value.split(" ").map(word => if word == "" { [] } else { box(skew(ax: -11deg, word)) }).join(" ")
  } else { words(((value, gap),)) }
  if style.contains("b") { text(weight: 600, shown) } else { shown }
}
#let runs(parts) = parts.map(run).join()
#let paragraph(one) = {
  if one.kind == "text" { par(one.lines.map(runs).join(linebreak())) }
  else if one.kind == "bullets" { list(indent: 2mm, body-indent: 2.5mm, spacing: 0.8em, ..one.items.map(runs)) }
  else if one.kind == "numbers" { enum(start: one.start, indent: 2mm, body-indent: 2.5mm, spacing: 0.8em, ..one.items.map(runs)) }
  else {
    set text(size: 0.94em)
    set par(justify: false)
    table(columns: one.head.len(), stroke: (x, y) => (bottom: if y == 0 { 0.8pt + accent } else { 0.4pt + rgb("#9fb0b4") }),
      inset: (x: 2.5mm, y: 1.7mm), align: left + top,
      table.header(..one.head.map(cell => text(weight: 600, runs(cell)))), ..one.rows.map(row => row.map(runs)).sum(default: ()))
  }
}
#let closing = {
  v(1mm)
  par(letter.closing)
  if letter.signature == none { v(15mm) } else if letter.signature == "space" { v(25mm) } else {
    // The picture of the signature: ink on a clear background, checked and drawn anew by app/services/signature.py
    v(-1mm)
    image(bytes(letter.signature.png), format: "png", width: letter.signature.width * 1mm, alt: "Unterschrift")
    v(-3mm)
  }
  par({
    letter.sender.name
    for one in letter.sender.under { linebreak(); text(size: 0.9em, one) }
  })
  if letter.enclosures.len() > 0 {
    v(4mm)
    set text(size: 0.9em, hyphenate: false)
    set par(justify: false)
    par({
      strong(if letter.enclosures.len() > 1 { "Anlagen" } else { "Anlage" })
      for one in letter.enclosures { linebreak(); one }
    })
  }
}
#for one in letter.blocks.slice(0, -1) { paragraph(one) }
// The closing never stands alone on a page: a short last paragraph goes along with it, a long one sticks to it.
#let last = letter.blocks.last()
#if letter.keep_last {
  block(breakable: false, { paragraph(last); closing })
} else {
  block(sticky: true, paragraph(last))
  block(breakable: false, closing)
}
