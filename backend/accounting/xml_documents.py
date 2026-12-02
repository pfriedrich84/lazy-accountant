"""Entity-safe XML format inspection, separate from accounting extraction.

Known e-invoice containers may be retained/read without importing invoice facts.
Recognition is not XSD, EN16931, signature or semantic invoice validation.
Unknown XML and unsupported CAMT versions still fail closed.
"""

from defusedxml import ElementTree

from .camt import SUPPORTED_NAMESPACES, parse_camt

EINVOICE_ROOTS = {
    "{urn:oasis:names:specification:ubl:schema:xsd:Invoice-2}Invoice": "ubl_invoice",
    "{urn:oasis:names:specification:ubl:schema:xsd:CreditNote-2}CreditNote": "ubl_credit_note",
    "{urn:un:unece:uncefact:data:standard:CrossIndustryInvoice:100}CrossIndustryInvoice": "cii_invoice",
}


def inspect_xml(data):
    root = ElementTree.fromstring(data, forbid_dtd=True, forbid_entities=True, forbid_external=True)
    namespace = root.tag[1:].split("}", 1)[0] if root.tag.startswith("{") else ""
    if namespace in SUPPORTED_NAMESPACES:
        # Preserve the CAMT result contract and its stricter statement checks.
        return parse_camt(data)
    format_name = EINVOICE_ROOTS.get(root.tag)
    if not format_name:
        raise ValueError("Nicht unterstütztes XML-Format oder CAMT-Version.")
    return {
        "format": format_name,
        "namespace": namespace,
        "root": root.tag.split("}", 1)[1],
        "validation": "well_formed_xml_only",
        "processing_supported": False,
        "notice": "XML-Struktur sicher gelesen; keine XSD-/EN16931-Validierung oder Rechnungsdatenübernahme.",
    }
