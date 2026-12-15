"""Plot handover latency against added control RTT and export the figure as PDF and PNG."""
import argparse
import csv
import math
from pathlib import Path
import shutil
import subprocess
from tempfile import TemporaryDirectory


def main():
    p = argparse.ArgumentParser(description=__doc__)
    p.add_argument("analysis", type=Path)
    args = p.parse_args()
    out = args.analysis.resolve()
    with (out / "curve-summary.csv").open(encoding="utf8", newline="") as stream:
        rows = list(csv.DictReader(stream))
    if [int(row["added_rtt_ms"]) for row in rows] != [0, 50, 100, 250, 500, 1000, 2000]:
        raise ValueError("Expected all seven RTT settings in increasing order")
    values = [[float(row[key]) for key in ("off_mean_ms", "off_ci95_half_ms", "on_mean_ms", "on_ci95_half_ms")]
              for row in rows]
    points = ["    {} {} {} {} {} {}".format(row["added_rtt_ms"], *["{:.3f}".format(v) for v in vals], i)
              for i, (row, vals) in enumerate(zip(rows, values))]
    tex = Path(__file__).with_name("fig-pof-control-delay.tex.in").read_text(encoding="utf8")
    top = max(4100, 100 * math.ceil(max(max(off+oc, on+nc) for off, oc, on, nc in values)/100))
    low = min(110, math.floor(min(on-nc for _, _, on, nc in values)))
    high = max(130, math.ceil(max(on+nc for _, _, on, nc in values)))
    tex = tex.replace("@ROWS@", "\n".join(points)).replace("ymax=4100", "ymax={}".format(top))
    tex = tex.replace("ymin=110, ymax=130", "ymin={}, ymax={}".format(low, high))
    restricted = any(int(row["restricted_at_10s"]) for row in rows)
    ylabel = "10 s restricted mean handover latency (ms)" if restricted else r"Handover latency $T_{\mathrm{ho}}$ (ms)"
    counts = ""
    if restricted or any(int(r[m+"_observed_data"]) < 30 for r in rows for m in ("off","on")):
        def pair_counts(row, metric):
            return row["off_"+metric]+"/"+row["on_"+metric]
        table = [("Added RTT (ms)",[r["added_rtt_ms"] for r in rows]),
                 ("Interests by 10 s",[pair_counts(r,"recovered_10s") for r in rows]),
                 ("Data observed",[pair_counts(r,"observed_data") for r in rows])]
        body = " ".join(" & ".join([title]+v)+r" \\" for title,v in table)
        counts = (r"\node[anchor=north,font=\scriptsize] at (current bounding box.south) {"
                  r"\setlength{\tabcolsep}{2pt}\begin{tabular}{lrrrrrrr}"
                  r"\multicolumn{8}{c}{Counts: disabled/enabled, 30 starts per arm}\\" + body +
                  r"\end{tabular}};")
    tex = tex.replace("@Y_LABEL@",ylabel).replace("@COUNTS@",counts)
    if top > 4100:
        tex = tex.replace("ytick={0,1000,2000,3000,4000},","")
    if high>150 or low<90:
        tex = tex.replace("ytick={110,120,130},","")
    (out / "fig-pof-control-delay.tex").write_text(tex, encoding="utf8")
    wrapper = r"""\documentclass[tikz,border=3mm]{standalone}
\usepackage{pgfplots}
\pgfplotsset{compat=1.18}
\newcommand{\statimlabelfont}{\footnotesize}
\newcommand{\statimfigurefont}{\small}
\begin{document}
\input{fig-pof-control-delay}
\end{document}
"""
    (out / "control-delay-curve.tex").write_text(wrapper, encoding="utf8")
    with TemporaryDirectory() as tmp:
        tmp=Path(tmp)
        for name in ("control-delay-curve.tex","fig-pof-control-delay.tex"):
            shutil.copyfile(out/name,tmp/name)
        for _ in range(2):
            res=subprocess.run(["pdflatex","-no-shell-escape","-interaction=nonstopmode","-halt-on-error","control-delay-curve.tex"],
                               cwd=tmp,stdout=subprocess.PIPE,stderr=subprocess.STDOUT)
            if res.returncode:
                raise RuntimeError(res.stdout.decode(errors="replace")[-3000:])
        shutil.copyfile(tmp/"control-delay-curve.pdf",out/"control-delay-curve.pdf")
        subprocess.run(["pdftoppm","-r","300","-png","-singlefile",str(out/"control-delay-curve.pdf"),
                        str(out/"control-delay-curve")],check=True)


if __name__=="__main__":
    main()
