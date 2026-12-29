// A letter after DIN 5008, form B. app/services/letter_layout.py passes the letter as JSON.
// Its words are only ever data: nothing of it is evaluated, no file is read and no package is loaded.
#let letter = json(bytes(sys.inputs.letter))
#let classic = letter.design == "classic"
#let accent = if classic { black } else { rgb("#0f5a66") }
#let grey = rgb("#4a575c")
#let left-edge = 25mm
#let top-edge = 27mm

#set document(title: letter.title, author: letter.sender.name, date: datetime(..letter.day))
#set text(
  font: (if classic { "Source Serif 4" } else { "Source Sans 3" }, "DejaVu Sans"),
  size: if classic { 10.5pt } else { 11pt }, lang: "de", hyphenate: true,
)
#set par(justify: classic, leading: 0.65em, spacing: 1.15em)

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
  footer: context if counter(page).final().at(0) > 1 {
    set text(8.5pt, fill: grey)
    align(center)[Seite #here().page() von #counter(page).final().at(0)]
  },
)

#let at(x, y, width, body) = place(top + left, dx: x - left-edge, dy: y - top-edge, block(width: width, body))

// Letterhead
#if classic {
  at(left-edge, 13mm, 165mm, align(center, {
    fit(165mm, 17pt, text(tracking: 1.2pt, letter.sender.name))
    v(-3mm)
    fit(165mm, 9pt, text(fill: grey, words(letter.sender.address)))
    v(-1.5mm)
    line(length: 100%, stroke: 0.5pt)
  }))
} else {
  at(left-edge, 16mm, 165mm, {
    grid(columns: (1fr, auto), column-gutter: 6mm, align: bottom,
      fit(95mm, 17pt, text(weight: 600, fill: accent, letter.sender.name)),
      fit(64mm, 8.5pt, text(fill: grey, words(letter.sender.address))))
    v(-1mm)
    line(length: 100%, stroke: 0.9pt + accent)
  })
}

// The window of the envelope, see WINDOW_MM
#at(left-edge, 57mm, 80mm, fit(80mm, 7pt, text(fill: grey, letter.sender.line)))
#for (index, one) in letter.recipient.enumerate() {
  at(left-edge, 63.5mm + index * 5mm, 80mm, fit(80mm, 10.5pt, words(one)))
}

#at(125mm, 57mm, 65mm, {
  set par(justify: false)
  grid(columns: (22mm, 1fr), row-gutter: 2.2mm,
    ..letter.facts.map(((label, value)) => (text(8.5pt, fill: grey, label), text(9.5pt, value))).flatten())
})

#v(103mm - top-edge)
#block(text(weight: 600, size: 1.12em, fill: accent, hyphenate: false, par(justify: false, words(letter.subject))))
#v(3mm)

#let paragraph(lines) = par(lines.map(words).join(linebreak()))
#let closing = {
  v(1mm)
  par(letter.closing)
  if letter.signature == none { v(15mm) } else if letter.signature == "space" { v(25mm) } else {
    // The picture of the signature: ink on a clear background, checked and drawn anew by app/services/signature.py
    v(-1mm)
    image(bytes(letter.signature.png), format: "png", width: letter.signature.width * 1mm, alt: "Unterschrift")
    v(-3mm)
  }
  par(letter.sender.name)
}
#for one in letter.paragraphs.slice(0, -1) { paragraph(one) }
// The closing never stands alone on a page: a short last paragraph goes along with it, a long one sticks to it.
#let last = letter.paragraphs.last()
#if letter.keep_last {
  block(breakable: false, { paragraph(last); closing })
} else {
  block(sticky: true, paragraph(last))
  block(breakable: false, closing)
}
