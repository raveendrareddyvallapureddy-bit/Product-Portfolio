"""Sample instructions written for these tests in RBI's format. They are not RBI text."""
import io

FILLER = ("The regulated entity shall ensure that the borrower is informed in writing of the terms, the charges and the "
          "grievance process before the loan is sanctioned, and shall keep a record of that communication for audit. ")

HTML_2022 = f"""<!DOCTYPE html><html><head><title>Notifications</title></head><body>
<nav>Home | About | Notifications</nav>
<div id="content"><table><tr><td>
<p>RBI/2022-23/111</p><p>DOR.CRE.REC.66/21.07.001/2022-23</p><p>September 2, 2022</p>
<p>All Commercial Banks and Non-Banking Financial Companies</p>
<p>Guidelines on Sample Lending</p>
<p>1. These guidelines set out how regulated entities shall deal with lending service providers in sample lending. {FILLER}</p>
<p>2. Every loan shall be disbursed directly into the bank account of the borrower, without any pass-through account of the lending service provider. {FILLER}</p>
<p>3. A Key Fact Statement shall be given to the borrower before the loan agreement is executed. {FILLER}</p>
<p>4. These guidelines shall come into effect from the date of issue. {FILLER}</p>
</td></tr></table></div>
<footer>Copyright notice</footer></body></html>"""


def pdf_2025() -> bytes:
    from reportlab.lib.pagesizes import A4
    from reportlab.pdfgen import canvas

    paras = [
        "RBI/2025-26/36",
        "DOR.STR.REC.19/21.07.001/2025-26",
        "May 8, 2025",
        "Reserve Bank of India (Sample Lending) Directions, 2025",
        "Chapter I: Preliminary",
        "1. Preamble",
        "The Reserve Bank, being satisfied that it is necessary in the public interest, hereby issues these Directions. " + FILLER,
        "2. Short title and commencement",
        "i. These Directions shall be called the Reserve Bank of India (Sample Lending) Directions, 2025.",
        "ii. These Directions shall come into force immediately except for para 6, which shall come into effect from November 1, 2025, and para 17, which shall come into effect from June 15, 2025.",
        "Chapter II: Arrangements with service providers",
        "6. Arrangements involving multiple lenders",
        "Where a lending service provider shows offers from multiple lenders, it shall show every matching offer with the name of each lender and the annual percentage rate. " + FILLER,
        "9. Loan disbursal",
        "All loan disbursals shall be made directly into the bank account of the borrower, with no pass-through account of the lending service provider. " + FILLER,
        "17. Reporting of digital lending apps",
        "Every regulated entity shall report each digital lending app it uses to the Reserve Bank through the portal. " + FILLER,
        "Annex III: List of circulars repealed with the issuance of these Directions",
        "1. DOR.CRE.REC.66/21.07.001/2022-23 dated September 2, 2022 on Guidelines on Sample Lending",
    ]
    buf = io.BytesIO()
    c = canvas.Canvas(buf, pagesize=A4)
    y = 800
    for p in paras:
        words, line = p.split(), ""
        lines = []
        for w in words:
            if len(line) + len(w) > 90:
                lines.append(line)
                line = w
            else:
                line = (line + " " + w).strip()
        lines.append(line)
        for l in lines:
            if y < 60:
                c.showPage()
                y = 800
            c.drawString(40, y, l)
            y -= 14
        y -= 10
    c.save()
    return buf.getvalue()


NOT_RBI = "<html><head><title>Home | Official website of Reserve Bank of India</title></head><body><p>Welcome</p></body></html>"
