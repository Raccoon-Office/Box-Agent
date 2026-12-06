// Shared Word defaults; no dependency on the caller's working directory.
const spec = require('./default_styles.json');

function formatStyle(style) {
  const paragraph = {
    alignment: style.id === 'Title' ? 'center' : 'left',
    spacing: {
      before: style.space_before_pt * 20,
      after: style.space_after_pt * 20,
      line: spec.line_spacing * 240,
      lineRule: 'auto',
    },
    keepNext: style.id !== 'Normal',
    widowControl: true,
  };
  if (style.id.startsWith('Heading')) {
    paragraph.outlineLevel = Number(style.id.slice('Heading'.length)) - 1;
  }
  return {
    run: {
      font: { ...spec.fonts },
      size: style.size_pt * 2,
      sizeComplexScript: style.size_pt * 2,
      color: spec.color,
      bold: style.id !== 'Normal',
      italics: false,
    },
    paragraph,
  };
}

function defaultWordStyles() {
  const styles = { default: {}, paragraphStyles: [] };
  for (const style of spec.styles) {
    const formatting = formatStyle(style);
    if (style.id === 'Normal') styles.default.document = formatStyle(style);
    // docx already defines Title and Heading1..6. Configure those defaults
    // instead of appending duplicate style IDs, which readers resolve differently.
    if (style.id === 'Title' || /^Heading[1-6]$/.test(style.id)) {
      styles.default[style.id.toLowerCase()] = formatting;
    } else {
      styles.paragraphStyles.push({
        id: style.id,
        name: style.name,
        ...(style.id === 'Normal' ? {} : { basedOn: 'Normal' }),
        next: 'Normal',
        quickFormat: true,
        ...formatting,
      });
    }
  }
  return styles;
}

module.exports = { defaultWordStyles };
