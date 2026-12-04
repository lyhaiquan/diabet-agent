"""Dựng kb/graph/curated.json: thuốc, biến chứng, khuyến nghị, tác dụng phụ cho đồ thị tri thức.

Mỗi cạnh mang một câu trích (`quote`) phải có NGUYÊN VĂN trong nguồn; script tải lại nguồn và dừng nếu một câu
không khớp, nên không có cạnh nào dựa trên trí nhớ của người viết. Nguồn đều thuộc phạm vi công cộng của chính phủ
Mỹ hoặc đã có trong kb/:

- Nhãn thuốc FDA (openFDA, https://open.fda.gov): chống chỉ định, cảnh báo, tác dụng phụ, chỉ định.
- NIDDK (NIH): các trang về thuốc, biến chứng thận, mắt, bàn chân, tim mạch, hạ đường huyết, quản lý bệnh.
- MedlinePlus trong kb/ (biến chứng, thuốc, chế độ ăn, tăng đường huyết).

    python tools/build_kg_curated.py            # tải nguồn, kiểm câu trích, ghi kb/graph/curated.json

Mức độ: đây là tri thức tham chiếu cho Advisor ("nhãn FDA ghi..."), không phải phác đồ. Một nhóm thuốc được đại diện
bằng nhãn của một hoạt chất (ghi trong `label_drug`), nên câu trích nói về hoạt chất đó.
"""
import json
import re
import sys
import unicodedata
from datetime import date
from pathlib import Path

ROOT = Path(__file__).resolve().parent.parent
sys.path.insert(0, str(ROOT / "src"))
OUT = ROOT / "kb" / "graph" / "curated.json"
UA = {"User-Agent": "DiaCare-MAS/1.0 (student project; knowledge ingestion)"}

NIDDK = "https://www.niddk.nih.gov/health-information/diabetes/overview/"
WEB_SOURCES = {
    "niddk_meds": ("NIDDK: Insulin, Medicines, & Other Diabetes Treatments", NIDDK + "insulin-medicines-treatments"),
    "niddk_kidney": ("NIDDK: Diabetic Kidney Disease", NIDDK + "preventing-problems/diabetic-kidney-disease"),
    "niddk_heart": ("NIDDK: Diabetes, Heart Disease, & Stroke", NIDDK + "preventing-problems/heart-disease-stroke"),
    "niddk_eye": ("NIDDK: Diabetic Eye Disease", NIDDK + "preventing-problems/diabetic-eye-disease"),
    "niddk_foot": ("NIDDK: Diabetes & Foot Problems", NIDDK + "preventing-problems/foot-problems"),
    "niddk_low": ("NIDDK: Low Blood Glucose (Hypoglycemia)", NIDDK + "preventing-problems/low-blood-glucose-hypoglycemia"),
    "niddk_manage": ("NIDDK: Managing Diabetes", NIDDK + "managing-diabetes"),
}
# Nhãn FDA một hoạt chất (set_id cố định để tải lại đúng nhãn đó).
FDA_LABELS = {
    "fda_metformin": ("metformin", "011de1a5-1ac0-4831-9e8d-26ec79ba2205"),
    "fda_glimepiride": ("glimepiride", "0003458f-352a-46fa-9d99-230daa76ae29"),
    "fda_sitagliptin": ("sitagliptin (JANUVIA)", "194c3718-5eb5-4cf5-85d0-2bb1ed8293b8"),
    "fda_empagliflozin": ("empagliflozin (JARDIANCE)", "1782b947-4a72-4feb-a488-1469d9af82bd"),
    "fda_dapagliflozin": ("dapagliflozin (FARXIGA)", "01f90c94-71cb-4a1f-81ff-8004b850529b"),
    "fda_semaglutide": ("semaglutide (OZEMPIC/RYBELSUS viên)", "27f15fac-7d98-4114-a2ec-92494a91da98"),
    "fda_tirzepatide": ("tirzepatide (MOUNJARO)", "0818426a-53eb-4db7-9609-bbae1e7a3964"),
    "fda_pioglitazone": ("pioglitazone", "0331400c-b163-4856-bfb0-965470247cb3"),
    "fda_insulin_glargine": ("insulin glargine (BASAGLAR)", "0ad21db3-2b1c-4ed9-a687-bdd6a74d0aae"),
    "fda_acarbose": ("acarbose", "067c0adc-7322-489d-9baa-1d061b37be36"),
    "fda_repaglinide": ("repaglinide", "3b150917-e2fd-4366-af83-ebc1d7297ca9"),
    "fda_atorvastatin": ("atorvastatin", "00afce9b-48c9-487a-a738-e359c005c707"),
    "fda_lisinopril": ("lisinopril", "021831ab-dfeb-40fc-aede-4aa1fbb8d918"),
}
FDA_FIELDS = ("indications_and_usage", "contraindications", "boxed_warning", "warnings_and_cautions",
              "warnings", "adverse_reactions")
KB_SOURCES = ("medlineplus_diabetes_complications.txt", "medlineplus_diabetes_medicines.txt",
              "medlineplus_diabetic_diet.txt", "medlineplus_hyperglycemia.txt")

# ---------- nút ----------
# vi: cách gọi tiếng Việt để nối câu hỏi vào nút (so khớp không dấu, nguyên từ).
DRUGS = {
    "METFORMIN": ("Metformin", "biguanide", ["metformin", "glucophage"]),
    "SULFONYLUREA": ("Nhóm sulfonylurea (glimepiride, gliclazide)", "sulfonylurea",
                     ["sulfonylurea", "glimepiride", "gliclazide", "diamicron", "amaryl", "glibenclamide"]),
    "DPP4": ("Nhóm ức chế DPP-4 (sitagliptin, linagliptin)", "DPP-4 inhibitor",
             ["dpp-4", "dpp4", "sitagliptin", "januvia", "linagliptin", "trajenta", "vildagliptin", "galvus"]),
    "SGLT2": ("Nhóm ức chế SGLT2 (empagliflozin, dapagliflozin)", "SGLT2 inhibitor",
              ["sglt2", "sglt-2", "empagliflozin", "jardiance", "dapagliflozin", "forxiga", "farxiga"]),
    "GLP1": ("Nhóm đồng vận GLP-1 (semaglutide, liraglutide)", "GLP-1 receptor agonist",
             ["glp-1", "glp1", "semaglutide", "ozempic", "rybelsus", "liraglutide", "victoza", "dulaglutide",
              "trulicity"]),
    "TIRZEPATIDE": ("Tirzepatide (đồng vận GIP/GLP-1)", "GIP/GLP-1 receptor agonist", ["tirzepatide", "mounjaro"]),
    "TZD": ("Pioglitazone (nhóm thiazolidinedione)", "thiazolidinedione", ["pioglitazone", "glitazone", "tzd"]),
    "INSULIN": ("Insulin", "insulin", ["insulin", "tiêm insulin", "glargine", "lantus"]),
    "ACARBOSE": ("Acarbose (ức chế alpha-glucosidase)", "alpha-glucosidase inhibitor", ["acarbose", "glucobay"]),
    "GLINIDE": ("Repaglinide (nhóm glinide)", "meglitinide", ["repaglinide", "novonorm", "glinide"]),
    "STATIN": ("Statin (atorvastatin...)", "HMG-CoA reductase inhibitor",
               ["statin", "atorvastatin", "rosuvastatin", "simvastatin", "thuốc mỡ máu", "thuốc hạ mỡ máu"]),
    "ACEI_ARB": ("Thuốc ức chế men chuyển / chẹn thụ thể angiotensin (ACE/ARB)", "ACE inhibitor / ARB",
                 ["ức chế men chuyển", "lisinopril", "enalapril", "perindopril", "losartan", "telmisartan",
                  "valsartan", "ace", "arb"]),
}
COMPLICATIONS = {
    "COMP_KIDNEY": ("Bệnh thận do đái tháo đường", ["thận", "suy thận", "bệnh thận", "đạm niệu", "albumin niệu",
                                                    "tiểu đạm"]),
    "COMP_EYE": ("Bệnh mắt do đái tháo đường (võng mạc)", ["mắt", "võng mạc", "mờ mắt", "thị lực", "mù"]),
    "COMP_NEUROPATHY": ("Bệnh thần kinh do đái tháo đường", ["thần kinh", "tê bì", "tê chân", "tê tay",
                                                             "châm chích", "kiến bò"]),
    "COMP_FOOT": ("Biến chứng bàn chân", ["bàn chân", "loét chân", "loét bàn chân", "cắt cụt", "vết loét"]),
    "COMP_GUM": ("Bệnh nướu, răng miệng", ["răng", "nướu", "lợi", "nha chu"]),
    "COMP_SEXUAL": ("Rối loạn tình dục, bàng quang", ["rối loạn cương", "tình dục", "bàng quang", "sinh lý"]),
    "COMP_SKIN": ("Bệnh ngoài da, nhiễm trùng da", ["ngoài da", "nhiễm trùng da", "bệnh da", "ngứa da"]),
    "DKA": ("Nhiễm toan ceton do đái tháo đường", ["nhiễm toan", "ceton", "keton", "dka"]),
    "HYPERGLYCEMIA": ("Tăng đường huyết", ["tăng đường huyết"]),
}
CONDITIONS = {   # tình trạng dùng làm đích cho chống chỉ định / thận trọng
    "HEART_FAILURE": ("Suy tim", ["suy tim"]),
    "MTC_MEN2": ("Tiền sử ung thư tuyến giáp thể tủy (bản thân/gia đình) hoặc MEN 2",
                 ["ung thư tuyến giáp", "tuyến giáp", "men 2"]),
    "PANCREATITIS": ("Viêm tụy", ["viêm tụy", "tụy"]),
    "PREGNANCY": ("Mang thai", ["mang thai", "có bầu", "có thai"]),
    "LIVER_DISEASE": ("Bệnh gan nặng (suy gan cấp, xơ gan mất bù)", ["xơ gan", "suy gan", "bệnh gan"]),
    "BLADDER_CANCER": ("Ung thư bàng quang", ["ung thư bàng quang"]),
}
ADVERSE = {
    "AE_LACTIC_ACIDOSIS": "Nhiễm toan lactic",
    "AE_B12": "Thiếu vitamin B12",
    "AE_GI": "Rối loạn tiêu hoá (buồn nôn, tiêu chảy, đầy hơi)",
    "AE_WEIGHT_GAIN": "Tăng cân",
    "AE_EDEMA": "Phù, giữ nước",
    "AE_FRACTURE": "Gãy xương (tăng ở nữ)",
    "AE_GENITAL_INFECTION": "Nhiễm nấm đường sinh dục",
}
TESTS = {
    "UACR": "Albumin niệu (xét nghiệm nước tiểu)",
    "EGFR": "eGFR (mức lọc cầu thận, xét nghiệm máu)",
    "EYE_EXAM": "Khám mắt giãn đồng tử",
    "FOOT_EXAM": "Khám bàn chân (cảm giác, mạch)",
}

# ---------- cạnh: (chủ thể, quan hệ, đối tượng, nguồn, câu trích, ghi chú) ----------
T2D = "T2D"
GLY = "glycemic control in adults with type 2 diabetes mellitus"
E = [
    # Metformin
    ("METFORMIN", "treats", T2D, "niddk_meds", "Most people with type 2 diabetes start with metformin pills.", ""),
    ("METFORMIN", "helps_with", "OBESITY", "niddk_meds", "This drug may help you lose a small amount of weight.", ""),
    ("METFORMIN", "contraindicated_in", "COMP_KIDNEY", "fda_metformin",
     "Severe renal impairment (eGFR below 30 mL/min/1.73 m 2", "suy thận nặng, eGFR dưới 30"),
    ("METFORMIN", "contraindicated_in", "DKA", "fda_metformin",
     "Acute or chronic metabolic acidosis, including diabetic ketoacidosis", ""),
    ("METFORMIN", "may_cause", "AE_LACTIC_ACIDOSIS", "fda_metformin",
     "Postmarketing cases of metformin-associated lactic acidosis have resulted in death", "cảnh báo đóng khung"),
    ("METFORMIN", "may_cause", "AE_B12", "fda_metformin", "Metformin may lower vitamin B12 levels.", ""),
    ("METFORMIN", "may_cause", "AE_GI", "fda_metformin",
     "the most common adverse reactions (>5.0%) are diarrhea, nausea/vomiting, flatulence", ""),
    # Sulfonylurea
    ("SULFONYLUREA", "treats", T2D, "fda_glimepiride", GLY, ""),
    ("SULFONYLUREA", "may_cause", "HYPOGLYCEMIA", "fda_glimepiride",
     "All sulfonylureas, including glimepiride, can cause severe hypoglycemia", ""),
    ("SULFONYLUREA", "may_cause", "AE_WEIGHT_GAIN", "fda_glimepiride",
     "Glimepiride, like all sulfonylureas, can cause weight gain", ""),
    # DPP-4
    ("DPP4", "treats", T2D, "fda_sitagliptin", GLY, ""),
    ("DPP4", "caution_in", "PANCREATITIS", "fda_sitagliptin", "If pancreatitis is suspected, promptly discontinue JANUVIA.", ""),
    ("DPP4", "caution_in", "HEART_FAILURE", "fda_sitagliptin",
     "Consider risks and benefits of JANUVIA in patients who have known risk factors for heart failure.", ""),
    ("DPP4", "caution_in", "COMP_KIDNEY", "fda_sitagliptin",
     "A dosage adjustment is recommended in patients with moderate or severe renal impairment", "cần chỉnh liều"),
    # SGLT2
    ("SGLT2", "treats", T2D, "fda_empagliflozin", GLY, ""),
    ("SGLT2", "contraindicated_in", "COMP_KIDNEY", "fda_empagliflozin", "Patients on dialysis", "đang lọc máu"),
    ("SGLT2", "reduces_risk_of", "HEART_FAILURE", "fda_empagliflozin",
     "to reduce the risk of cardiovascular death and hospitalization for heart failure in adults with heart failure", ""),
    ("SGLT2", "reduces_risk_of", "HEART_DISEASE", "fda_empagliflozin",
     "to reduce the risk of cardiovascular death in adults with type 2 diabetes mellitus", ""),
    ("SGLT2", "reduces_risk_of", "COMP_KIDNEY", "fda_dapagliflozin",
     "To reduce the risk of sustained eGFR decline, end-stage kidney disease", ""),
    ("SGLT2", "may_cause", "DKA", "fda_empagliflozin",
     "Assess patients who present with signs and symptoms of metabolic acidosis for ketoacidosis, regardless of "
     "blood glucose level.", ""),
    ("SGLT2", "may_cause", "AE_GENITAL_INFECTION", "fda_empagliflozin", "Genital Mycotic Infections", ""),
    # GLP-1
    ("GLP1", "treats", T2D, "fda_semaglutide", GLY, ""),
    ("GLP1", "helps_with", "OBESITY", "niddk_meds", "may make you feel less hungry and help you lose some weight", ""),
    ("GLP1", "reduces_risk_of", "HEART_DISEASE", "fda_semaglutide",
     "to reduce the risk of major adverse cardiovascular (CV) events", ""),
    ("GLP1", "contraindicated_in", "MTC_MEN2", "fda_semaglutide",
     "A personal or family history of medullary thyroid carcinoma (MTC)", "cảnh báo đóng khung"),
    ("GLP1", "caution_in", "PANCREATITIS", "fda_semaglutide", "Discontinue if pancreatitis is suspected.", ""),
    ("GLP1", "caution_in", "COMP_EYE", "fda_semaglutide",
     "Diabetic Retinopathy Complications: Has been reported in a cardiovascular outcomes trial", ""),
    ("GLP1", "may_cause", "AE_GI", "fda_semaglutide",
     "The majority of reports of nausea, vomiting and/or diarrhea occurred during dose escalation.", ""),
    # Tirzepatide
    ("TIRZEPATIDE", "treats", T2D, "fda_tirzepatide", "to improve glycemic control in adults and pediatric patients 10 years of age and older with type 2 diabetes mellitus", ""),
    ("TIRZEPATIDE", "contraindicated_in", "MTC_MEN2", "fda_tirzepatide",
     "A personal or family history of medullary thyroid carcinoma (MTC)", "cảnh báo đóng khung"),
    ("TIRZEPATIDE", "may_cause", "AE_GI", "fda_tirzepatide",
     "The majority of reports of nausea, vomiting, and/or diarrhea occurred during dose escalation", ""),
    # TZD
    ("TZD", "treats", T2D, "fda_pioglitazone", GLY, ""),
    ("TZD", "contraindicated_in", "HEART_FAILURE", "fda_pioglitazone",
     "Initiation in patients with established NYHA Class III or IV heart failure", "suy tim NYHA III–IV"),
    ("TZD", "may_cause", "HEART_FAILURE", "fda_pioglitazone",
     "cause or exacerbate congestive heart failure in some patients", "cảnh báo đóng khung"),
    ("TZD", "may_cause", "AE_EDEMA", "fda_pioglitazone", "Dose-related edema may occur.", ""),
    ("TZD", "may_cause", "AE_FRACTURE", "fda_pioglitazone", "Fractures: Increased incidence in female patients.", ""),
    ("TZD", "caution_in", "BLADDER_CANCER", "fda_pioglitazone", "Do not use in patients with active bladder cancer.", ""),
    # Insulin
    ("INSULIN", "treats", T2D, "niddk_meds", "These medicines may include diabetes pills or medicines you inject, such as insulin.", ""),
    ("INSULIN", "may_cause", "HYPOGLYCEMIA", "fda_insulin_glargine",
     "Hypoglycemia is the most common adverse reaction associated with insulins", ""),
    ("INSULIN", "may_cause", "AE_WEIGHT_GAIN", "fda_insulin_glargine", "lipodystrophy, pruritus, rash, edema, and weight gain", ""),
    ("INSULIN", "contraindicated_in", "HYPOGLYCEMIA", "fda_insulin_glargine", "During episodes of hypoglycemia", "trong cơn hạ đường huyết"),
    ("INSULIN", "safe_in", "PREGNANCY", "niddk_meds", "Insulin is safe to take while you are pregnant.", ""),
    # Acarbose, glinide
    ("ACARBOSE", "treats", T2D, "fda_acarbose", "type 2 diabetes mellitus", ""),
    ("ACARBOSE", "may_cause", "AE_GI", "fda_acarbose", "the incidences of abdominal pain, diarrhea, and flatulence were 19%, 31%, and 74%", ""),
    ("ACARBOSE", "contraindicated_in", "DKA", "fda_acarbose",
     "Acarbose tablets are contraindicated in patients with diabetic ketoacidosis or cirrhosis.", ""),
    ("ACARBOSE", "contraindicated_in", "LIVER_DISEASE", "fda_acarbose",
     "Acarbose tablets are contraindicated in patients with diabetic ketoacidosis or cirrhosis.", "xơ gan"),
    ("GLINIDE", "treats", T2D, "fda_repaglinide", GLY, ""),
    ("GLINIDE", "may_cause", "HYPOGLYCEMIA", "fda_repaglinide", "Repaglinide may cause hypoglycemia.", ""),
    # Statin, ACE/ARB
    ("STATIN", "reduces_risk_of", "HEART_DISEASE", "fda_atorvastatin",
     "MI and stroke in adults with type 2 diabetes mellitus with multiple risk factors for CHD", ""),
    ("STATIN", "reduces_risk_of", "STROKE", "fda_atorvastatin",
     "MI and stroke in adults with type 2 diabetes mellitus with multiple risk factors for CHD", ""),
    ("STATIN", "treats", "HIGH_CHOL", "niddk_heart",
     "you may need to take medicine, such as a statin, to lower your cholesterol levels and protect your heart", ""),
    ("STATIN", "contraindicated_in", "LIVER_DISEASE", "fda_atorvastatin", "Acute liver failure or decompensated cirrhosis", ""),
    ("ACEI_ARB", "treats", "HIGH_BP", "fda_lisinopril", "Treatment of hypertension in adults", ""),
    ("ACEI_ARB", "reduces_risk_of", "COMP_KIDNEY", "niddk_kidney",
     "Each has been found to slow kidney damage in people with diabetes who have high blood pressure and DKD.", ""),
    ("ACEI_ARB", "contraindicated_in", "PREGNANCY", "niddk_kidney",
     "ACE inhibitors and ARBs are not safe for women who are pregnant.", ""),
    # Biến chứng (MedlinePlus, kb/)
    ("COMP_EYE", "complication_of", T2D, "medlineplus_diabetes_complications.txt", "Eye disease, due to changes in fluid levels", ""),
    ("COMP_FOOT", "complication_of", T2D, "medlineplus_diabetes_complications.txt",
     "Foot problems, caused by damage to the nerves and reduced blood flow to your feet.", ""),
    ("COMP_GUM", "complication_of", T2D, "medlineplus_diabetes_complications.txt", "Gum disease and other dental problems", ""),
    ("HEART_DISEASE", "complication_of", T2D, "medlineplus_diabetes_complications.txt",
     "Heart disease and stroke, caused by damage to your blood vessels", ""),
    ("STROKE", "complication_of", T2D, "medlineplus_diabetes_complications.txt",
     "Heart disease and stroke, caused by damage to your blood vessels", ""),
    ("COMP_KIDNEY", "complication_of", T2D, "medlineplus_diabetes_complications.txt",
     "Kidney disease, due to damage to the blood vessels in your kidneys.", ""),
    ("COMP_NEUROPATHY", "complication_of", T2D, "medlineplus_diabetes_complications.txt", "Nerve problems (diabetic neuropathy)", ""),
    ("COMP_SEXUAL", "complication_of", T2D, "medlineplus_diabetes_complications.txt", "Sexual and bladder problems", ""),
    ("COMP_SKIN", "complication_of", T2D, "medlineplus_diabetes_complications.txt",
     "People with diabetes are also more likely to have infections, including skin infections.", ""),
    ("HYPERGLYCEMIA", "complication_of", T2D, "medlineplus_diabetes_complications.txt",
     "blood glucose levels that are too high (hyperglycemia) or too low for you (hypoglycemia)", ""),
    ("HYPOGLYCEMIA", "complication_of", T2D, "medlineplus_diabetes_complications.txt",
     "blood glucose levels that are too high (hyperglycemia) or too low for you (hypoglycemia)", ""),
    ("DKA", "complication_of", T2D, "medlineplus_hyperglycemia.txt",
     "If your blood glucose levels get very high, you can develop diabetes-related ketoacidosis (DKA).", ""),
    ("COMP_NEUROPATHY", "leads_to", "COMP_FOOT", "medlineplus_diabetes_complications.txt",
     "Foot problems, caused by damage to the nerves and reduced blood flow to your feet.", ""),
    ("HYPERGLYCEMIA", "leads_to", "DKA", "medlineplus_hyperglycemia.txt",
     "If your blood glucose levels get very high, you can develop diabetes-related ketoacidosis (DKA).", ""),
    ("HIGH_BP", "worsens", "COMP_KIDNEY", "medlineplus_diabetes_complications.txt",
     "Many people with diabetes develop high blood pressure. That can also damage your kidneys.", ""),
    ("HIGH_CHOL", "worsens", "HEART_DISEASE", "niddk_heart",
     "High levels of LDL cholesterol raise your risk of developing heart disease.", ""),
    ("SMOKING", "worsens", "HEART_DISEASE", "niddk_heart",
     "both smoking and diabetes narrow blood vessels", ""),
    ("COMP_KIDNEY", "screened_by", "UACR", "niddk_kidney", "Your health care professional will check your urine for albumin", ""),
    ("COMP_KIDNEY", "screened_by", "EGFR", "niddk_kidney",
     "will also do a blood test to see how well your kidneys are filtering your blood", ""),
    ("COMP_EYE", "screened_by", "EYE_EXAM", "niddk_eye",
     "Having a full, dilated eye exam is the best way to check for eye problems from diabetes.", ""),
    ("COMP_FOOT", "screened_by", "FOOT_EXAM", "niddk_foot",
     "At least once a year, get a thorough foot exam, including a check of the feeling and pulses in your feet.", ""),
]

# Khuyến nghị: (id, tên tiếng Việt, nguồn, câu trích, [áp dụng cho], [liên quan: thuốc/xét nghiệm/món ăn])
RECS = [
    ("REC_A1C_GOAL", "Mục tiêu HbA1c dưới 7% với đa số người bệnh (bác sĩ có thể đặt khác)", "niddk_manage",
     "For most people with diabetes, their goal is an A1C level below 7%.", [T2D], ["hba1c"]),
    ("REC_BP_GOAL", "Huyết áp mục tiêu dưới 140/90 mmHg với đa số người bệnh (theo NIDDK)", "niddk_heart",
     "The blood pressure goal for most people with diabetes is below 140/90 mm Hg.", [T2D, "HIGH_BP"], []),
    ("REC_ABC", "Theo dõi bộ ba A1C, huyết áp, cholesterol", "niddk_heart",
     "Know your diabetes ABCs to help you manage your blood glucose, blood pressure, and cholesterol.",
     [T2D, "HEART_DISEASE"], ["hba1c"]),
    ("REC_ACTIVITY", "Vận động cường độ vừa ít nhất 150 phút mỗi tuần (ví dụ đi bộ nhanh)", "niddk_manage",
     "Try to get at least 150 minutes of moderate-intensity physical activity, such as brisk walking, each week.",
     [T2D, "INACTIVITY", "PREDIABETES"], []),
    ("REC_WEIGHT", "Thừa cân, béo phì: hỏi nhóm điều trị cách quản lý cân nặng", "niddk_manage",
     "If you are overweight or have obesity, ask your health care team how you can manage your weight", ["OBESITY"], []),
    ("REC_QUIT_SMOKING", "Bỏ thuốc lá để giảm nguy cơ bệnh tim", "niddk_heart",
     "Stop smoking if you have diabetes to lower your chances of developing heart disease.",
     ["SMOKING", "HEART_DISEASE"], []),
    ("REC_SLEEP", "Ngủ đủ giấc", "niddk_manage",
     "Getting enough sleep may improve your mood, energy level, and blood glucose level.", [T2D], []),
    ("REC_STRESS", "Học cách giảm căng thẳng kéo dài", "niddk_kidney",
     "Long-term stress can raise your blood glucose and blood pressure, but you can learn ways to lower your stress.",
     [T2D, "DEPRESSION"], []),
    ("REC_STATIN_40", "Trên 40 tuổi có thể cần thuốc hạ cholesterol như statin (bác sĩ quyết định)", "niddk_heart",
     "If you are over 40 years old, you may need to take medicine, such as a statin, to lower your cholesterol "
     "levels and protect your heart.", ["HIGH_CHOL", "AGE", "HEART_DISEASE"], ["STATIN"]),
    ("REC_KIDNEY_TEST", "Kiểm tra thận: albumin niệu và eGFR", "niddk_kidney",
     "Health care professionals use blood and urine tests to check for diabetic kidney disease.",
     ["COMP_KIDNEY"], ["UACR", "EGFR"]),
    ("REC_KIDNEY_GOALS", "Đạt mục tiêu đường huyết và huyết áp để làm chậm bệnh thận", "niddk_kidney",
     "The best way to slow or prevent diabetes-related kidney disease is to try to reach your blood glucose and "
     "blood pressure goals.", ["COMP_KIDNEY", "HIGH_BP"], []),
    ("REC_SALT", "Hạn chế muối (natri) trong bữa ăn", "niddk_kidney",
     "limit salt and sodium", ["COMP_KIDNEY", "HIGH_BP"], []),
    ("REC_EYE_EXAM", "Khám mắt giãn đồng tử ít nhất mỗi năm một lần", "niddk_eye",
     "have a dilated eye exam at least once a year", ["COMP_EYE"], ["EYE_EXAM"]),
    ("REC_FOOT_DAILY", "Tự kiểm tra bàn chân mỗi ngày", "niddk_foot",
     "Checking your feet each day will help you spot problems early before they get worse.",
     ["COMP_FOOT", "COMP_NEUROPATHY"], []),
    ("REC_FOOT_EXAM", "Khám bàn chân kỹ (cảm giác, mạch) ít nhất mỗi năm", "niddk_foot",
     "At least once a year, get a thorough foot exam, including a check of the feeling and pulses in your feet.",
     ["COMP_FOOT", "COMP_NEUROPATHY"], ["FOOT_EXAM"]),
    ("REC_SHOES", "Luôn đi giày và tất, giày vừa chân", "niddk_foot", "Wear shoes and socks at all times.", ["COMP_FOOT"], []),
    ("REC_HYPO_STEPS", "Đường huyết dưới 70 mg/dL: xử trí theo hướng dẫn, đợi 15 phút rồi đo lại", "niddk_low",
     "If your blood glucose level is below your target or less than 70 mg/dL, follow these steps",
     ["HYPOGLYCEMIA"], ["fpg"]),
    ("REC_GLUCAGON", "Hỏi bác sĩ về bộ glucagon dùng khi cấp cứu hạ đường huyết", "niddk_low",
     "Your doctor can prescribe you a glucagon kit for use in case of an emergency.", ["HYPOGLYCEMIA"], ["INSULIN"]),
    ("REC_DENTIST", "Khám răng định kỳ để phát hiện bệnh nướu", "niddk_manage",
     "a dentist to check for gum diseases and other dental problems", ["COMP_GUM"], []),
    ("REC_NO_SELF_CHANGE", "Không tự đổi hay ngưng thuốc tiểu đường; hỏi bác sĩ trước", "medlineplus_diabetes_medicines.txt",
     "You should not change or stop your diabetes medicines on your own. Talk to your provider first.",
     [T2D], list(DRUGS)),
    ("REC_FOOD_GROUPS", "Ăn đa dạng thực phẩm lành mạnh từ mọi nhóm", "medlineplus_diabetic_diet.txt",
     "Eating the right foods for diabetes means eating a variety of healthy foods from all the food groups",
     [T2D, "HEALTHY_DIET"], []),
    ("REC_WHOLE_GRAINS", "Ưu tiên ngũ cốc nguyên hạt (gạo lứt, yến mạch)", "medlineplus_diabetic_diet.txt",
     "Whole grains, such as whole wheat, brown rice, barley, quinoa, and oats", [T2D],
     ["food:cơm gạo lứt", "food:cháo yến mạch"]),
    ("REC_LEAN_PROTEIN", "Chọn đạm nạc: thịt nạc, gà, cá, trứng, các loại hạt, đậu phụ", "medlineplus_diabetic_diet.txt",
     "Proteins, such as lean meats, chicken, turkey, fish, eggs, nuts, beans, lentils, and tofu", [T2D],
     ["food:thịt gà", "food:thịt lợn nạc", "food:cá rô phi", "food:trứng gà luộc", "food:đậu phụ",
      "food:đậu phộng", "food:hạt điều"]),
    ("REC_LOWFAT_DAIRY", "Chọn sữa ít béo hoặc không béo (sữa, sữa chua)", "medlineplus_diabetic_diet.txt",
     "Nonfat or low-fat dairy, such as milk, yogurt, and cheese", [T2D], ["food:sữa tươi", "food:sữa chua"]),
    ("REC_LIMIT_SUGARY_DRINKS", "Hạn chế đồ uống thêm đường (nước ép, nước ngọt có ga)", "medlineplus_diabetic_diet.txt",
     "Drinks with added sugars, such as juice, regular soda, and regular sports or energy drinks", [T2D, "OBESITY"],
     ["food:nước ngọt có ga", "food:nước cam"]),
    ("REC_LIMIT_SWEETS", "Hạn chế đồ ngọt (kẹo, bánh, kem)", "medlineplus_diabetic_diet.txt",
     "Sugary foods, such as candy, cookies, cake, ice cream", [T2D], ["food:đường", "food:sữa đặc"]),
]

# Nhóm thực phẩm do dự án tự phân (không lấy từ nguồn ngoài).
FOOD_GROUPS = {
    "FG_STARCH": ("Tinh bột, ngũ cốc", ["cơm trắng", "cơm gạo lứt", "xôi", "bún", "miến khô", "bánh mì",
                                        "khoai lang luộc", "khoai tây luộc", "ngô luộc", "cháo yến mạch", "mì gói"]),
    "FG_PROTEIN": ("Thịt, cá, trứng, đậu phụ", ["thịt gà", "thịt lợn nạc", "thịt bò", "cá rô phi", "trứng gà luộc",
                                                "đậu phụ", "tôm"]),
    "FG_DAIRY": ("Sữa và chế phẩm", ["sữa tươi", "sữa chua", "sữa đặc", "sữa đậu nành"]),
    "FG_VEG": ("Rau", ["rau muống", "bắp cải", "cà rốt", "bông cải xanh", "cà chua", "dưa chuột", "bí đỏ",
                       "mướp đắng", "giá đỗ"]),
    "FG_FRUIT": ("Trái cây", ["chuối", "cam", "táo", "xoài", "đu đủ", "dưa hấu", "nho", "bưởi", "sầu riêng", "mít",
                              "vải", "nhãn", "ổi"]),
    "FG_SUGAR": ("Đồ ngọt, đồ uống có đường", ["nước cam", "đường", "mật ong", "nước ngọt có ga"]),
    "FG_NUTS": ("Các loại hạt", ["đậu phộng", "hạt điều"]),
}


def nz(s):
    """Chuẩn hoá để so khớp nguyên văn: NFC, gộp khoảng trắng, bỏ khoảng trắng trước dấu câu."""
    s = unicodedata.normalize("NFC", s).replace("­", "")
    s = re.sub(r"\s+", " ", s)
    s = re.sub(r"\s+([.,;:!?)])", r"\1", s)
    return re.sub(r"\(\s+", "(", s).strip()


def fetch_sources():
    import httpx
    from diacare import web_ingest as w
    texts, meta = {}, {}
    today = date.today().isoformat()
    for sid, (title, url) in WEB_SOURCES.items():
        html, final = w.fetch_page(url)
        texts[sid] = nz(w.extract_article(html)["text"])
        meta[sid] = dict(name=title, url=final, publisher="NIDDK (NIH)", license="public domain (US government)",
                         fetched=today)
    with httpx.Client(headers=UA, timeout=30) as c:
        for sid, (drug, set_id) in FDA_LABELS.items():
            r = c.get("https://api.fda.gov/drug/label.json", params={"search": f'set_id:"{set_id}"', "limit": 1})
            r.raise_for_status()
            x = r.json()["results"][0]
            texts[sid] = nz(" ".join(" ".join(x.get(f) or []) for f in FDA_FIELDS))
            meta[sid] = dict(name=f"Nhãn thuốc FDA: {drug}", url=f"https://dailymed.nlm.nih.gov/dailymed/lookup.cfm?setid={set_id}",
                             publisher="U.S. FDA (openFDA)", license="public domain (US government)",
                             fetched=today, label_version=x.get("effective_time"))
    for fn in KB_SOURCES:
        texts[fn] = nz((ROOT / "kb" / fn).read_text(encoding="utf-8"))
    return texts, meta


def build(texts, meta):
    nodes = []
    for nid, (name, cls, vi) in DRUGS.items():
        nodes.append(dict(id=nid, label="Drug", name=name, drug_class=cls, vi=vi))
    for nid, (name, vi) in COMPLICATIONS.items():
        nodes.append(dict(id=nid, label="Complication", name=name, vi=vi))
    for nid, (name, vi) in CONDITIONS.items():
        nodes.append(dict(id=nid, label="Condition", name=name, vi=vi))
    nodes += [dict(id=k, label="AdverseEffect", name=v) for k, v in ADVERSE.items()]
    nodes += [dict(id=k, label="LabTest", name=v) for k, v in TESTS.items()]
    edges, bad = [], []

    def check(src, quote):
        if nz(quote) not in texts[src]:
            bad.append((src, quote))

    for s, rel, o, src, quote, note in E:
        check(src, quote)
        e = dict(s=s, rel=rel, o=o, source=src, quote=nz(quote))
        if note:
            e["note"] = note
        if src.startswith("fda_"):
            e["label_drug"] = FDA_LABELS[src][0]
        edges.append(e)
    for rid, name, src, quote, targets, involves in RECS:
        check(src, quote)
        nodes.append(dict(id=rid, label="Recommendation", name=name))
        for t in targets:
            edges.append(dict(s=rid, rel="recommended_for", o=t, source=src, quote=nz(quote)))
        for t in involves:
            edges.append(dict(s=rid, rel="involves", o=t, source=src, quote=nz(quote)))
    for gid, (name, foods) in FOOD_GROUPS.items():
        nodes.append(dict(id=gid, label="FoodCategory", name=name))
        for f in foods:
            edges.append(dict(s="food:" + f, rel="belongs_to", o=gid, source="project"))
    if bad:
        for src, q in bad:
            print(f"KHÔNG KHỚP [{src}]: {q}")
        sys.exit(f"{len(bad)} câu trích không có nguyên văn trong nguồn; không ghi tệp.")
    used = {e["source"] for e in edges} - {"project"}
    sources = {k: v for k, v in meta.items() if k in used}
    return {"note": __doc__.split("\n\n")[0], "sources": sources, "nodes": nodes, "edges": edges}


def main():
    texts, meta = fetch_sources()
    data = build(texts, meta)
    OUT.write_text(json.dumps(data, ensure_ascii=False, indent=1), encoding="utf-8")
    print(f"{len(data['nodes'])} nút, {len(data['edges'])} cạnh, {len(data['sources'])} nguồn web -> {OUT}")


if __name__ == "__main__":
    for st in (sys.stdout, sys.stderr):
        st.reconfigure(encoding="utf-8")
    main()
