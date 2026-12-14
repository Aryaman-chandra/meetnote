package ml

import (
	"regexp"
	"strings"

	"github.com/Aryaman-chandra/meetnote/internal/models"
)

var (
	devanagariTokenRe = regexp.MustCompile(`[\x{0900}-\x{097F}]+`)
	spaceBeforeDotRe  = regexp.MustCompile(`\s+\.`)
)

var commonHinglishWords = map[string]string{
	"मैं": "mai", "मै": "mai", "में": "mein", "मे": "mein",
	"है": "hai", "हैं": "hain", "हूँ": "hu", "हूं": "hu", "हो": "ho",
	"था": "tha", "थी": "thi", "थे": "the", "थीं": "thi",
	"ये": "ye", "यह": "ye", "वो": "wo", "वह": "wo",
	"हम": "hum", "तुम": "tum", "आप": "aap",
	"तुम्हारे": "tumhare", "तुम्हारा": "tumhara", "तुम्हारी": "tumhari",
	"हमारे": "hamare", "हमारा": "hamara", "हमारी": "hamari",
	"मेरे": "mere", "मेरा": "mera", "मेरी": "meri", "मुझे": "mujhe",
	"उनका": "unka", "उनकी": "unki", "उनके": "unke", "उनको": "unko",
	"उसका": "uska", "उसकी": "uski", "उसके": "uske", "उसको": "usko",
	"इसका": "iska", "इसकी": "iski", "इसके": "iske", "इसको": "isko",
	"अपना": "apna", "अपनी": "apni", "अपने": "apne",
	"सब": "sab", "कुछ": "kuch", "कोई": "koi", "किसी": "kisi",
	"नहीं": "nahi", "नही": "nahi", "ना": "na", "हाँ": "haan", "हां": "haan", "हा": "ha", "जी": "ji",
	"ठीक": "thik", "अच्छा": "accha", "अच्छी": "acchi", "अच्छे": "acche",
	"क्या": "kya", "क्यों": "kyu", "क्यो": "kyu", "क्योंकि": "kyuki", "क्योकि": "kyuki",
	"कैसे": "kaise", "कैसा": "kaisa", "कैसी": "kaisi", "कब": "kab",
	"कहाँ": "kahan", "कहां": "kahan", "कहा": "kaha",
	"यहाँ": "yahan", "यहां": "yahan", "वहाँ": "wahan", "वहां": "wahan",
	"और": "aur", "या": "ya", "तो": "toh", "भी": "bhi", "ही": "hi",
	"कि": "ki", "की": "ki", "के": "ke", "का": "ka", "को": "ko",
	"से": "se", "पर": "par", "पे": "pe", "तक": "tak",
	"लेकिन": "lekin", "मगर": "magar", "अगर": "agar", "बल्कि": "balki",
	"जब": "jab", "तब": "tab", "अब": "ab", "अभी": "abhi", "फिर": "phir", "पिर": "phir",
	"सिर्फ": "sirf", "बस": "bas", "वैसे": "waise", "ऐसे": "aise", "ऐसा": "aisa", "जैसे": "jaise",
	"इसलिए": "isliye", "बहुत": "bahut", "ज़्यादा": "zyada", "ज्यादा": "zyada", "जादा": "zyada",
	"थोड़ा": "thoda", "थोड़ी": "thodi", "थोड़े": "thode",
	"बिल्कुल": "bilkul", "ज़रूरी": "zaroori", "जरूरी": "zaroori", "ज़रूर": "zaroor", "जरूर": "zaroor",
	"मतलब": "matlab", "बात": "baat", "बातें": "baatein", "काम": "kaam",
	"लोग": "log", "लोगों": "logon", "साथ": "sath", "पास": "paas",
	"बाद": "baad", "पहले": "pehle", "आज": "aaj", "कल": "kal", "सुबह": "subah", "शाम": "shaam", "रात": "raat",
	"भाई": "bhai", "यार": "yaar", "दोस्त": "dost", "दीदी": "didi", "घर": "ghar", "बाहर": "bahar",
	"सही": "sahi", "गलत": "galat", "नया": "naya", "नई": "nayi", "बड़ा": "bada", "छोटा": "chota",
	"पूरा": "poora", "पूरी": "poori", "वाला": "wala", "वाली": "wali", "वाले": "wale",
	"चीज़": "cheez", "चीज": "cheez", "तरीके": "tarike", "पैसा": "paisa", "पैसे": "paise",
	"रुपये": "rupaye", "रुपए": "rupaye", "रूपय": "rupaye",
	"देख": "dekh", "देखो": "dekho", "लूंगा": "lunga", "लूँगा": "lunga", "लूंगी": "lungi",
	"दूंगा": "dunga", "दूँगा": "dunga", "करूंगा": "karunga", "करूँगा": "karunga",
	"करना": "karna", "करके": "karke", "करते": "karte", "करता": "karta",
	"रहा": "raha", "रही": "rahi", "रहे": "rahe",
	"गया": "gaya", "गई": "gayi", "गए": "gaye", "आया": "aaya", "आए": "aaye",
	"लिया": "liya", "दिया": "diya", "किया": "kiya", "हुआ": "hua", "हुई": "hui",
	"होता": "hota", "होती": "hoti", "होते": "hote", "होगा": "hoga", "होगी": "hogi", "होंगे": "honge",
	"सकता": "sakta", "सकती": "sakti", "सकते": "sakte", "चाहिए": "chahiye",
	"पड़ेगा": "padega", "लगता": "lagta", "बोल": "bol", "बोला": "bola", "सोच": "soch", "पता": "pata",
	"समझ": "samajh", "शुरू": "shuru", "खत्म": "khatam", "चालू": "chalu", "बंद": "band", "बाकी": "baki",
	"वापस": "wapas", "एकदम": "ekdam", "शायद": "shayad", "सच": "sach",
	"मीटिंग": "meeting", "ऑफिस": "office", "बिजनेस": "business", "बिज़नेस": "business",
	"आइडिया": "idea", "प्रॉडक्ट": "product", "प्रोडक्ट": "product", "कंपनी": "company",
	"टीम": "team", "टीम्स": "teams", "टाइम": "time", "प्रोजेक्ट": "project", "क्लाइंट": "client",
	"मार्केट": "market", "डिमांड": "demand", "स्टॉक": "stock", "स्केल": "scale", "मार्जिन": "margin",
	"फिल्ड": "field", "फील्ड": "field", "प्रोफेशनली": "professionally", "एक्जिक्यूट": "execute",
	"डिरेक्शन": "direction", "अल्टिमेटली": "ultimately", "जॉइन": "join", "जोइन": "join",
	"सॉफ्टवेयर": "software", "क्रेडेंशियल्स": "credentials", "डिफरेंस": "difference",
	"सिस्टम": "system", "मॉडल": "model", "डिजाइन": "design", "टेस्ट": "test", "रिलीज": "release",
	"अपडेट": "update", "फीचर": "feature", "डेटा": "data", "इश्यू": "issue", "कॉल": "call",
	"मैसेज": "message", "ईमेल": "email", "रिपोर्ट": "report", "बजट": "budget", "प्राइस": "price", "प्लान": "plan",
}

var indepVowels = map[rune]string{
	'अ': "a", 'आ': "aa", 'इ': "i", 'ई': "ee", 'उ': "u", 'ऊ': "oo",
	'ऋ': "ri", 'ए': "e", 'ऐ': "ai", 'ओ': "o", 'औ': "au", 'ऑ': "o", 'ॲ': "a",
}

var matras = map[rune]string{
	'ा': "a", 'ि': "i", 'ी': "i", 'ु': "u", 'ू': "u", 'ृ': "ri",
	'े': "e", 'ै': "ai", 'ो': "o", 'ौ': "au", 'ॉ': "o", 'ॅ': "e",
}

var consonants = map[rune]string{
	'क': "k", 'ख': "kh", 'ग': "g", 'घ': "gh", 'ङ': "ng",
	'च': "ch", 'छ': "chh", 'ज': "j", 'झ': "jh", 'ञ': "ny",
	'ट': "t", 'ठ': "th", 'ड': "d", 'ढ': "dh", 'ण': "n",
	'त': "t", 'थ': "th", 'द': "d", 'ध': "dh", 'न': "n",
	'प': "p", 'फ': "ph", 'ब': "b", 'भ': "bh", 'म': "m",
	'य': "y", 'र': "r", 'ल': "l", 'ळ': "l", 'व': "v",
	'श': "sh", 'ष': "sh", 'स': "s", 'ह': "h",
	'\u0958': "q", '\u0959': "kh", '\u095a': "gh", '\u095b': "z", '\u095c': "d", '\u095d': "dh", '\u095e': "f",
}

var nuktaOverrides = map[rune]string{
	'क': "q", 'ख': "kh", 'ग': "gh", 'ज': "z", 'ड': "d", 'ढ': "dh", 'फ': "f",
}

type devUnit struct {
	kind   string // "V", "C", "RAW"
	base   rune
	roman  string
	halant bool
	matra  string
	nasal  bool
}

func isLabial(r rune) bool {
	switch r {
	case 'प', 'फ', 'ब', 'भ', 'म', '\u095e':
		return true
	}
	return false
}

func keepClusterFinalSchwa(r rune) bool {
	switch r {
	case 'य', 'र', 'व', 'ल', 'न', 'म':
		return true
	}
	return false
}

func transliterateWord(word string) string {
	if rep, ok := commonHinglishWords[word]; ok {
		return rep
	}
	runes := []rune(word)
	var units []devUnit
	for i := 0; i < len(runes); {
		r := runes[i]
		if r == '।' || r == '॥' {
			units = append(units, devUnit{kind: "RAW", roman: "."})
			i++
			continue
		}
		if r >= '०' && r <= '९' {
			units = append(units, devUnit{kind: "RAW", roman: string(rune('0' + (r - '०')))})
			i++
			continue
		}
		if v, ok := indepVowels[r]; ok {
			nasal := false
			i++
			if i < len(runes) && (runes[i] == 'ं' || runes[i] == 'ँ') {
				nasal = true
				i++
			}
			units = append(units, devUnit{kind: "V", roman: v, nasal: nasal})
			continue
		}
		if c, ok := consonants[r]; ok {
			base := r
			rom := c
			i++
			if i < len(runes) && runes[i] == '़' {
				if ov, ok := nuktaOverrides[base]; ok {
					rom = ov
				}
				i++
			}
			halant := false
			matra := ""
			nasal := false
			if i < len(runes) && runes[i] == '्' {
				halant = true
				i++
			} else if i < len(runes) {
				if m, ok := matras[runes[i]]; ok {
					matra = m
					i++
				}
			}
			if i < len(runes) && (runes[i] == 'ं' || runes[i] == 'ँ') {
				nasal = true
				i++
			}
			if i < len(runes) && runes[i] == 'ः' {
				if matra == "" {
					matra = "ah"
				} else {
					matra += "h"
				}
				i++
			}
			units = append(units, devUnit{kind: "C", base: base, roman: rom, halant: halant, matra: matra, nasal: nasal})
			continue
		}
		if r == 'ं' || r == 'ँ' {
			units = append(units, devUnit{kind: "RAW", roman: "n"})
		} else if r == 'ः' {
			units = append(units, devUnit{kind: "RAW", roman: "h"})
		}
		i++
	}

	var b strings.Builder
	total := len(units)
	for idx, u := range units {
		switch u.kind {
		case "RAW":
			b.WriteString(u.roman)
		case "V":
			b.WriteString(u.roman)
			if u.nasal {
				if idx+1 < total && isLabial(units[idx+1].base) {
					b.WriteByte('m')
				} else {
					b.WriteByte('n')
				}
			}
		case "C":
			b.WriteString(u.roman)
			if u.halant {
				continue
			}
			if u.matra != "" {
				b.WriteString(u.matra)
			} else {
				prevHalant := idx > 0 && units[idx-1].kind == "C" && units[idx-1].halant
				isLast := idx == total-1
				keep := true
				if isLast {
					if total >= 2 && !(prevHalant && keepClusterFinalSchwa(u.base)) {
						keep = false
					}
				} else if idx > 0 && !prevHalant && !u.nasal {
					nxt := units[idx+1]
					if nxt.kind == "C" && !nxt.halant && nxt.matra != "" {
						keep = false
					}
				}
				if keep {
					b.WriteByte('a')
				}
			}
			if u.nasal {
				if idx+1 < total && isLabial(units[idx+1].base) {
					b.WriteByte('m')
				} else {
					b.WriteByte('n')
				}
			}
		}
	}
	return b.String()
}

func HasDevanagari(text string) bool {
	return devanagariTokenRe.MatchString(text)
}

func DevanagariToHinglish(text string) string {
	if text == "" || !HasDevanagari(text) {
		return text
	}
	out := devanagariTokenRe.ReplaceAllStringFunc(text, transliterateWord)
	return spaceBeforeDotRe.ReplaceAllString(out, ".")
}

func RomanizeSegments(segs []models.TranscriptSegment) {
	for i := range segs {
		segs[i].Text = DevanagariToHinglish(segs[i].Text)
		for j := range segs[i].Words {
			segs[i].Words[j].Word = DevanagariToHinglish(segs[i].Words[j].Word)
		}
	}
}
