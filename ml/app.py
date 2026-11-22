"""Демо-сервис: фото -> выбор лошади -> кандидаты с эталонами -> подтверждение специалистом.

streamlit run app.py -- --work work
"""
import argparse
import hashlib
import io
import sys
from pathlib import Path

import numpy as np
import pandas as pd
import streamlit as st
from PIL import Image, ImageOps

sys.path.insert(0, str(Path(__file__).resolve().parent))
from reid.detect import draw_detections, make_crops  # noqa: E402
from reid.engine import Engine  # noqa: E402

ap = argparse.ArgumentParser()
ap.add_argument("--work", default="work")
ap.add_argument("--no-local", action="store_true", help="без ключевых точек (быстрее на ноутбуке без GPU)")
args, _ = ap.parse_known_args()

st.set_page_config(page_title="Лошади Пржевальского — распознавание особей", layout="wide")


@st.cache_resource(show_spinner="Загружаю модели и архив…")
def get_engine(work, local):
    return Engine(work, load_local=local)


eng = get_engine(args.work, not args.no_local)
SS = st.session_state


def thumb(path, side=260):
    im = Image.open(path).convert("RGB")
    im.thumbnail((side, side))
    return im


def open_upload(f):
    return ImageOps.exif_transpose(Image.open(io.BytesIO(f.getvalue()))).convert("RGB")


st.sidebar.title("🐎 Пржевальский ID")
st.sidebar.metric("Особей в архиве", len(eng.identities))
st.sidebar.metric("Эталонных фото", len(eng.gal))
thr = (eng.fusion.get("open_set") or {}).get("threshold")
st.sidebar.caption(f"Дескрипторы: {', '.join(eng.fusion['names'])}")
if thr is not None:
    st.sidebar.caption(f"Порог «возможно, новая особь»: p < {thr:.2f}")
tab_id, tab_batch, tab_arch = st.tabs(["Распознать фото", "Пакетная обработка", "Архив"])

# =============================================================== single photo
with tab_id:
    up = st.file_uploader("Фото лошади (или группы)", type=["jpg", "jpeg", "png", "webp"])
    if up:
        key = hashlib.md5(up.getvalue()).hexdigest()
        if SS.get("key") != key:
            for kk in [k for k in SS.keys() if str(k).startswith("vis")]:
                del SS[kk]
            SS.key, SS.img = key, open_upload(up)
            with st.spinner("Ищу лошадей на фото…"):
                SS.dets = eng.detect(SS.img)
            SS.result = None
            SS.done = None
        img, dets = SS.img, SS.dets
        c1, c2 = st.columns([3, 2])
        with c2:
            if len(dets) == 0:
                st.warning("Лошадь не найдена детектором — используем кадр целиком.")
                sel = None
            elif len(dets) == 1:
                sel = 0
                st.success("На фото одна лошадь.")
            else:
                st.info(f"На фото {len(dets)} лошадей. Выберите, какую распознать:")
                sel = st.radio("Лошадь №", list(range(len(dets))), format_func=lambda i: f"№{i + 1}",
                               horizontal=True) or 0
        with c1:
            st.image(draw_detections(img, dets, sel))
        if SS.get("sel", -1) != sel:  # another horse picked -> old result is stale
            SS.sel, SS.result = sel, None
        raw, masked = make_crops(img, dets[sel] if sel is not None else None)
        with c2:
            st.image([raw, masked], caption=["кроп", "без фона (вход модели)"], width=200)
            small = min(raw.size) < 150
            if small:
                st.warning("Лошадь очень мелкая на кадре — точность ниже, проверьте внимательно.")
            if st.button("🔍 Найти в архиве", type="primary"):
                for kk in [k for k in SS.keys() if str(k).startswith("vis")]:
                    del SS[kk]
                with st.spinner("Сравниваю с архивом…"):
                    SS.result = eng.identify(raw, masked, k=5)
                    SS.crop = (raw, masked)
                    SS.done = None

        if SS.get("result"):
            cands, maybe_new, q_emb = SS.result
            raw, masked = SS.crop
            st.divider()
            if SS.get("done"):
                st.success(SS.done)
            if maybe_new:
                st.warning("Уверенность низкая: возможно, этой особи нет в архиве (новая лошадь) "
                           "или фото неудачное. Сверьте эталоны.")
            side_ru = {"left": "левый бок", "right": "правый бок", "unknown": "не определён (сравниваем со всеми)"}
            if getattr(eng, "vp", None) is not None:
                st.caption(f"Ракурс: {side_ru.get(getattr(eng, 'last_side', 'unknown'), '?')} — сравниваем с эталонами того же бока")
            st.subheader("Наиболее вероятные кандидаты")
            for r, c in enumerate(cands):
                with st.container(border=True):
                    cols = st.columns([1.2, 1, 1, 1, 1.1])
                    with cols[0]:
                        st.markdown(f"### {r + 1}. {c.identity}")
                        st.progress(min(1.0, max(0.0, c.score)) if eng.cal is not None else 0.0,
                                    text=f"вероятность {c.score:.0%}" if eng.cal is not None else f"score {c.score:.2f}")
                        if c.local_matches is not None:
                            st.caption(f"совпавших ключевых точек: {c.local_matches}")
                        if st.button("✅ Это она", key=f"ok{r}"):
                            eng.add_to_gallery(raw, masked, c.identity, q_emb, source=up.name, user_choice_rank=r + 1)
                            SS.done = f"Сохранено: {c.identity}. Фото добавлено в архив как новый эталон."
                            st.rerun()
                    for ci, gi in enumerate(c.ref_crops[:3]):
                        row = eng.crops.iloc[gi]
                        with cols[1 + ci]:
                            st.image(thumb(row.raw_path), caption=f"{row.season} · {str(row.timestamp)[:10]}")
                    with cols[4]:
                        if eng.local is not None and c.ref_crops and st.button("Показать совпадения", key=f"m{r}"):
                            from reid.local import draw_matches
                            ref = Image.open(eng.crops.iloc[c.ref_crops[0]].masked_path).convert("RGB")
                            n, k0, k1, s = eng.local.match(eng.local.features(masked), eng.local.features(ref))
                            SS[f"vis{r}"] = (draw_matches(masked, ref, k0, k1, s), n)
                    if SS.get(f"vis{r}"):
                        vis, n = SS[f"vis{r}"]
                        st.image(vis, caption=f"{n} совпадающих точек (зелёный = уверенно)")

            with st.expander("Нет правильного варианта — исправить вручную", expanded=maybe_new):
                cc1, cc2 = st.columns(2)
                with cc1:
                    other = st.selectbox("Выбрать особь из архива", [""] + list(eng.identities))
                    if st.button("Сохранить выбранную", disabled=not other):
                        rank = next((i + 1 for i, c in enumerate(cands) if c.identity == other), None)
                        eng.add_to_gallery(raw, masked, other, q_emb, source=up.name, user_choice_rank=rank)
                        SS.done = f"Исправлено на {other} и добавлено в архив."
                        st.rerun()
                with cc2:
                    new = st.text_input("Новая особь (кличка/номер)")
                    if st.button("Зарегистрировать новую", disabled=not new.strip()):
                        eng.add_to_gallery(raw, masked, new.strip(), q_emb, source=up.name, user_choice_rank=0)
                        SS.done = f"Новая особь «{new.strip()}» заведена в архиве."
                        st.rerun()

# =============================================================== batch
with tab_batch:
    st.write("Загрузите пачку фото: для каждой найденной лошади — топ-3 кандидата. "
             "Удобно для разбора нового фотоархива.")
    files = st.file_uploader("Фото", type=["jpg", "jpeg", "png", "webp"], accept_multiple_files=True, key="batch")
    if files and st.button("Обработать", type="primary"):
        rows, bar = [], st.progress(0.0)
        for i, f in enumerate(files):
            img = open_upload(f)
            dets = eng.detect(img) or [None]
            for k, d in enumerate(dets):
                raw, masked = make_crops(img, d)
                cands, maybe_new, _ = eng.identify(raw, masked, k=3)
                rows.append(dict(file=f.name, horse_no=k + 1, n_horses=len(dets) if dets[0] is not None else 0,
                                 **{f"top{j + 1}": c.identity for j, c in enumerate(cands)},
                                 p1=round(cands[0].score, 3), check=("проверить" if maybe_new else "")))
            bar.progress((i + 1) / len(files))
        df = pd.DataFrame(rows)
        st.dataframe(df)
        st.download_button("Скачать CSV", df.to_csv(index=False).encode("utf-8-sig"), "results.csv", "text/csv")

# =============================================================== archive
with tab_arch:
    g = eng.crops[eng.crops.identity != ""]
    stat = g.groupby("identity").agg(фото=("crop_id", "size"), сезоны=("season", lambda s: ", ".join(sorted(set(s)))))
    st.dataframe(stat)
    who = st.selectbox("Посмотреть особь", [""] + list(eng.identities), key="arch")
    if who:
        sub = g[g.identity == who].head(24)
        cols = st.columns(6)
        for i, row in enumerate(sub.itertuples()):
            cols[i % 6].image(thumb(row.raw_path, 200), caption=f"{row.season}")
