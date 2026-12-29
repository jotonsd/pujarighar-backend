# Seeds the Market Demand analyzer: its permissions (Dashboard → Market
# Demand: Demand Analyzer, Keyword List, Festival Calendar) and a starting
# list of Hindu religious products to check across Bangladesh. The admin can
# edit, add or switch off keywords afterwards from the Keyword List page.

from django.db import migrations

NEW_PERMISSIONS = [
    ('market_demand',    'view',   'বাজার চাহিদা বিশ্লেষণ', 'Demand Analyzer',    'দেখা',    'View'),
    ('market_demand',    'edit',   'বাজার চাহিদা বিশ্লেষণ', 'Demand Analyzer',    'বিশ্লেষণ চালানো ও অফলাইন চিহ্ন', 'Run analysis & offline mark'),
    ('market_keywords',  'view',   'চাহিদা কীওয়ার্ড তালিকা', 'Demand Keyword List', 'দেখা',    'View'),
    ('market_keywords',  'create', 'চাহিদা কীওয়ার্ড তালিকা', 'Demand Keyword List', 'যোগ করা', 'Add'),
    ('market_keywords',  'edit',   'চাহিদা কীওয়ার্ড তালিকা', 'Demand Keyword List', 'সম্পাদনা ও মুছে ফেলা', 'Edit & delete'),
    ('market_festivals', 'view',   'উৎসব ক্যালেন্ডার', 'Festival Calendar', 'দেখা',    'View'),
    ('market_festivals', 'create', 'উৎসব ক্যালেন্ডার', 'Festival Calendar', 'যোগ করা', 'Add'),
    ('market_festivals', 'edit',   'উৎসব ক্যালেন্ডার', 'Festival Calendar', 'সম্পাদনা ও মুছে ফেলা', 'Edit & delete'),
]

# (name_bn, name_en, category, festival kinds)
KEYWORDS = [
    # পূজার সামগ্রী
    ('পূজার সামগ্রী', 'Puja Samagri', 'PUJA_ITEMS', []),
    ('দশকর্মা সামগ্রী', 'Dashakarma Items', 'PUJA_ITEMS', []),
    ('কোশাকুশি', 'Kosha Kushi', 'PUJA_ITEMS', []),
    ('পঞ্চপাত্র', 'Panchapatra', 'PUJA_ITEMS', []),
    ('কুশাসন', 'Kush Asan', 'PUJA_ITEMS', []),
    ('পূজার আসন', 'Puja Asan', 'PUJA_ITEMS', []),
    ('গঙ্গাজল', 'Gangajal', 'PUJA_ITEMS', []),
    ('সিঁদুর', 'Sindoor', 'PUJA_ITEMS', []),
    ('আলতা', 'Alta', 'PUJA_ITEMS', []),
    ('চন্দন', 'Chandan', 'PUJA_ITEMS', []),
    ('চন্দন কাঠ', 'Sandalwood Stick', 'PUJA_ITEMS', []),
    ('কর্পূর', 'Camphor', 'PUJA_ITEMS', []),
    ('গুগ্গুল', 'Guggul', 'PUJA_ITEMS', []),
    ('ধুনো', 'Dhuno', 'PUJA_ITEMS', ['DURGA']),
    ('হোম সামগ্রী', 'Havan Samagri', 'PUJA_ITEMS', []),
    ('হোম কুণ্ড', 'Havan Kund', 'PUJA_ITEMS', []),
    ('পৈতে', 'Poite', 'PUJA_ITEMS', []),
    ('শালগ্রাম শিলা', 'Shaligram', 'PUJA_ITEMS', []),
    ('শিবলিঙ্গ', 'Shivling', 'PUJA_ITEMS', ['SHIVRATRI']),
    ('বাণলিঙ্গ', 'Banalinga', 'PUJA_ITEMS', ['SHIVRATRI']),
    ('গোমতী চক্র', 'Gomati Chakra', 'PUJA_ITEMS', ['LAKSHMI']),
    ('কড়ি', 'Kori Shell', 'PUJA_ITEMS', ['LAKSHMI']),
    ('কুমকুম', 'Kumkum', 'PUJA_ITEMS', []),
    ('অষ্টগন্ধ', 'Ashtagandha', 'PUJA_ITEMS', []),
    ('গোরোচনা', 'Gorochona', 'PUJA_ITEMS', []),
    ('আতপ চাল', 'Atop Chal', 'PUJA_ITEMS', []),
    ('বেলপাতা', 'Bel Pata', 'PUJA_ITEMS', ['SHIVRATRI']),
    ('তুলসী গাছ', 'Tulsi Plant', 'PUJA_ITEMS', []),
    ('নবপত্রিকা', 'Nabapatrika', 'PUJA_ITEMS', ['DURGA']),
    ('পূজার সরা', 'Puja Sora', 'PUJA_ITEMS', ['LAKSHMI']),
    ('কৃত্রিম ফুলের মালা', 'Artificial Flower Garland', 'PUJA_ITEMS', []),
    ('আবির', 'Abir Gulal', 'PUJA_ITEMS', ['DOL']),
    # মূর্তি ও ছবি
    ('দুর্গা মূর্তি', 'Durga Idol', 'IDOLS', ['DURGA']),
    ('কালী মূর্তি', 'Kali Idol', 'IDOLS', ['KALI']),
    ('লক্ষ্মী মূর্তি', 'Lakshmi Idol', 'IDOLS', ['LAKSHMI']),
    ('সরস্বতী মূর্তি', 'Saraswati Idol', 'IDOLS', ['SARASWATI']),
    ('গণেশ মূর্তি', 'Ganesh Idol', 'IDOLS', ['GANESH']),
    ('গোপাল মূর্তি', 'Gopal Idol', 'IDOLS', ['JANMASHTAMI']),
    ('রাধাকৃষ্ণ মূর্তি', 'Radha Krishna Idol', 'IDOLS', ['JANMASHTAMI', 'DOL']),
    ('শিব মূর্তি', 'Shiva Idol', 'IDOLS', ['SHIVRATRI']),
    ('জগন্নাথ মূর্তি', 'Jagannath Idol', 'IDOLS', ['RATH']),
    ('হনুমান মূর্তি', 'Hanuman Idol', 'IDOLS', []),
    ('বিশ্বকর্মা মূর্তি', 'Vishwakarma Idol', 'IDOLS', ['VISHWAKARMA']),
    ('মনসা মূর্তি', 'Manasa Idol', 'IDOLS', ['MANASA']),
    ('শনি ঠাকুরের মূর্তি', 'Shani Idol', 'IDOLS', []),
    ('লোকনাথ বাবার ছবি', 'Loknath Baba Photo', 'IDOLS', []),
    ('ঠাকুরের ছবি ফ্রেম', 'God Photo Frame', 'IDOLS', []),
    ('পিতলের মূর্তি', 'Brass Idol', 'IDOLS', []),
    ('গোপালের পোশাক', 'Gopal Dress', 'IDOLS', ['JANMASHTAMI']),
    ('গোপালের দোলনা', 'Gopal Jhula', 'IDOLS', ['JANMASHTAMI']),
    ('গোপালের মুকুট', 'Gopal Mukut', 'IDOLS', ['JANMASHTAMI']),
    ('ঠাকুরের সিংহাসন', 'Thakur Singhasan', 'IDOLS', []),
    ('জগন্নাথের পোশাক', 'Jagannath Dress', 'IDOLS', ['RATH']),
    ('রথ', 'Rath Toy', 'IDOLS', ['RATH']),
    ('প্রতিমার গয়না', 'Idol Jewellery', 'IDOLS', ['DURGA']),
    # মালা, শাঁখা-পলা
    ('শাঁখা', 'Shakha', 'MALA_JEWELLERY', []),
    ('পলা', 'Pola', 'MALA_JEWELLERY', []),
    ('শাঁখা পলা', 'Shakha Pola', 'MALA_JEWELLERY', []),
    ('লোহা বাঁধানো', 'Loha Bangle', 'MALA_JEWELLERY', []),
    ('রুদ্রাক্ষ মালা', 'Rudraksha Mala', 'MALA_JEWELLERY', ['SHIVRATRI']),
    ('পঞ্চমুখী রুদ্রাক্ষ', 'Panchamukhi Rudraksha', 'MALA_JEWELLERY', ['SHIVRATRI']),
    ('তুলসী মালা', 'Tulsi Mala', 'MALA_JEWELLERY', []),
    ('কণ্ঠী মালা', 'Kanthi Mala', 'MALA_JEWELLERY', []),
    ('জপমালা', 'Japa Mala', 'MALA_JEWELLERY', []),
    ('জপের থলি', 'Japa Mala Bag', 'MALA_JEWELLERY', []),
    ('স্ফটিক মালা', 'Sphatik Mala', 'MALA_JEWELLERY', []),
    ('চন্দন মালা', 'Chandan Mala', 'MALA_JEWELLERY', []),
    ('রক্তচন্দন মালা', 'Rakta Chandan Mala', 'MALA_JEWELLERY', ['KALI']),
    ('পদ্মবীজ মালা', 'Lotus Seed Mala', 'MALA_JEWELLERY', ['LAKSHMI']),
    ('মঙ্গলসূত্র', 'Mangalsutra', 'MALA_JEWELLERY', []),
    ('সিঁদুর কৌটো', 'Sindoor Box', 'MALA_JEWELLERY', []),
    ('কবচ', 'Kavach', 'MALA_JEWELLERY', []),
    # ধূপ, প্রদীপ ও আরতি
    ('ধূপকাঠি', 'Agarbatti', 'INCENSE_LAMP', []),
    ('ধূপ কোন', 'Dhoop Cone', 'INCENSE_LAMP', []),
    ('ধুনুচি', 'Dhunuchi', 'INCENSE_LAMP', ['DURGA']),
    ('পঞ্চপ্রদীপ', 'Panchapradip', 'INCENSE_LAMP', []),
    ('পিতলের প্রদীপ', 'Brass Diya', 'INCENSE_LAMP', ['KALI']),
    ('মাটির প্রদীপ', 'Clay Diya', 'INCENSE_LAMP', ['KALI']),
    ('প্রদীপের সলতে', 'Cotton Wick', 'INCENSE_LAMP', []),
    ('অখণ্ড প্রদীপ', 'Akhand Diya', 'INCENSE_LAMP', []),
    ('কর্পূরদানি', 'Camphor Holder', 'INCENSE_LAMP', []),
    ('আরতির থালা', 'Aarti Thali', 'INCENSE_LAMP', []),
    ('পূজার ঘণ্টা', 'Puja Bell', 'INCENSE_LAMP', []),
    ('শঙ্খ', 'Shankha Conch', 'INCENSE_LAMP', []),
    ('দক্ষিণাবর্তী শঙ্খ', 'Dakshinavarti Shankh', 'INCENSE_LAMP', ['LAKSHMI']),
    ('কাঁসর', 'Kanshor', 'INCENSE_LAMP', ['DURGA']),
    ('চামর', 'Chamor', 'INCENSE_LAMP', []),
    ('পূজার ঘি', 'Puja Ghee', 'INCENSE_LAMP', []),
    ('ইলেকট্রিক প্রদীপ', 'Electric Diya', 'INCENSE_LAMP', ['KALI']),
    ('দীপাবলির প্রদীপ', 'Diwali Diya', 'INCENSE_LAMP', ['KALI']),
    ('ফানুস', 'Fanus Sky Lantern', 'INCENSE_LAMP', ['KALI']),
    # পূজার পাত্র ও ঠাকুরঘর
    ('পূজার থালা', 'Puja Thala', 'UTENSILS', []),
    ('কাঁসার থালা', 'Kansa Thala', 'UTENSILS', []),
    ('পিতলের ঘটি', 'Brass Ghoti', 'UTENSILS', []),
    ('তামার কোশাকুশি', 'Copper Kosha Kushi', 'UTENSILS', []),
    ('তামার পাত্র', 'Copper Pot', 'UTENSILS', []),
    ('প্রসাদের থালা', 'Prasad Plate', 'UTENSILS', []),
    ('পূজার কলস', 'Puja Kalash', 'UTENSILS', []),
    ('মঙ্গলঘট', 'Mangal Ghat', 'UTENSILS', []),
    ('পিলসুজ', 'Pilsuj', 'UTENSILS', []),
    ('পূজার চৌকি', 'Puja Chowki', 'UTENSILS', []),
    ('ঠাকুরঘরের মন্দির', 'Home Temple', 'UTENSILS', []),
    ('কাঠের মন্দির', 'Wooden Mandir', 'UTENSILS', []),
    ('ফুলের সাজি', 'Puja Saji', 'UTENSILS', []),
    ('তামার টাট', 'Copper Tat', 'UTENSILS', []),
    ('গাড়ু', 'Garu', 'UTENSILS', []),
    ('কমণ্ডলু', 'Kamandalu', 'UTENSILS', []),
    ('লক্ষ্মীর ঝাঁপি', 'Lakshmi Jhapi', 'UTENSILS', ['LAKSHMI']),
    ('ভাইফোঁটার থালা', 'Bhai Phonta Thala', 'UTENSILS', ['BHAI_PHONTA']),
    # বস্ত্র
    ('ধুতি', 'Dhoti', 'CLOTHING', ['DURGA']),
    ('গরদ শাড়ি', 'Garad Saree', 'CLOTHING', ['DURGA']),
    ('লালপাড় সাদা শাড়ি', 'Lal Par Saree', 'CLOTHING', ['DURGA']),
    ('পূজার শাড়ি', 'Puja Saree', 'CLOTHING', ['DURGA']),
    ('বাসন্তী শাড়ি', 'Basanti Saree', 'CLOTHING', ['SARASWATI']),
    ('নামাবলী', 'Namaboli', 'CLOTHING', []),
    ('উত্তরীয়', 'Uttariya', 'CLOTHING', []),
    ('চেলি', 'Cheli', 'CLOTHING', []),
    ('পট্টবস্ত্র', 'Pattavastra', 'CLOTHING', []),
    ('ঠাকুরের বস্ত্র', 'Thakur Dress', 'CLOTHING', []),
    ('গামছা', 'Gamchha', 'CLOTHING', []),
    # বই ও পঞ্জিকা
    ('পঞ্জিকা', 'Panjika', 'BOOKS', ['BAISHAKH']),
    ('গুপ্তপ্রেস পঞ্জিকা', 'Gupta Press Panjika', 'BOOKS', ['BAISHAKH']),
    ('গীতা', 'Bhagavad Gita', 'BOOKS', []),
    ('শ্রীশ্রীচণ্ডী', 'Chandi Path', 'BOOKS', ['DURGA']),
    ('লক্ষ্মীর পাঁচালী', 'Lakshmi Panchali', 'BOOKS', ['LAKSHMI']),
    ('শনির পাঁচালী', 'Shani Panchali', 'BOOKS', []),
    ('মনসামঙ্গল', 'Manasa Mangal', 'BOOKS', ['MANASA']),
    ('রামায়ণ', 'Ramayan', 'BOOKS', []),
    ('মহাভারত', 'Mahabharat', 'BOOKS', []),
    ('পুরোহিত দর্পণ', 'Purohit Darpan', 'BOOKS', []),
    ('হনুমান চালিশা', 'Hanuman Chalisa', 'BOOKS', []),
    ('ব্রতকথা', 'Bratakatha', 'BOOKS', []),
    ('নিত্যকর্ম পদ্ধতি', 'Nityakarma Paddhati', 'BOOKS', []),
    ('হালখাতা', 'Hal Khata', 'BOOKS', ['BAISHAKH']),
    # বিবাহ ও সংস্কার
    ('টোপর', 'Topor', 'RITUAL', []),
    ('সোলার মুকুট', 'Shola Mukut', 'RITUAL', []),
    ('বিয়ের পিঁড়ি', 'Biyer Piri', 'RITUAL', []),
    ('গায়ে হলুদের ডালা', 'Gaye Holud Dala', 'RITUAL', []),
    ('বিয়ের তত্ত্ব সাজানো', 'Biyer Tatto', 'RITUAL', []),
    ('বরণডালা', 'Boron Dala', 'RITUAL', []),
    ('বিয়ের কুলো', 'Biyer Kulo', 'RITUAL', []),
    ('শ্রাদ্ধের সামগ্রী', 'Shraddha Samagri', 'RITUAL', []),
    ('অন্নপ্রাশনের থালা', 'Annaprashan Set', 'RITUAL', []),
    ('উপনয়ন সামগ্রী', 'Upanayan Samagri', 'RITUAL', []),
    ('গৃহপ্রবেশ সামগ্রী', 'Griha Pravesh Samagri', 'RITUAL', []),
    # নৈবেদ্য ও প্রসাদ
    ('বাতাসা', 'Batasha', 'OFFERINGS', []),
    ('নকুলদানা', 'Nokul Dana', 'OFFERINGS', []),
    ('কদমা', 'Kadma', 'OFFERINGS', []),
    ('মিছরি', 'Mishri', 'OFFERINGS', []),
    ('নারকেল নাড়ু', 'Narkel Naru', 'OFFERINGS', ['LAKSHMI']),
    ('খই', 'Khoi', 'OFFERINGS', ['LAKSHMI']),
    # সাজসজ্জা
    ('আলপনা স্টেনসিল', 'Alpana Stencil', 'DECOR', ['LAKSHMI']),
    ('রঙ্গোলি রং', 'Rangoli Color', 'DECOR', ['KALI']),
    ('তোরণ', 'Toran', 'DECOR', []),
    ('শোলার কাজ', 'Shola Craft', 'DECOR', ['DURGA']),
    ('ডাকের সাজ', 'Daker Saaj', 'DECOR', ['DURGA']),
    ('লক্ষ্মীর পা', 'Lakshmi Charan Sticker', 'DECOR', ['LAKSHMI']),
    ('স্বস্তিক স্টিকার', 'Swastik Sticker', 'DECOR', []),
    ('ওঁ স্টিকার', 'Om Sticker', 'DECOR', []),
    ('শুভ লাভ', 'Shubh Labh', 'DECOR', ['BAISHAKH']),
]


def seed(apps, schema_editor):
    Permission = apps.get_model('api', 'Permission')
    for module, action, label_bn, label_en, action_bn, action_en in NEW_PERMISSIONS:
        Permission.objects.get_or_create(
            module=module, action=action,
            defaults={'label_bn': f'{label_bn} — {action_bn}', 'label_en': f'{label_en} — {action_en}'},
        )
    MarketKeyword = apps.get_model('api', 'MarketKeyword')
    for name_bn, name_en, category, kinds in KEYWORDS:
        MarketKeyword.objects.get_or_create(
            name_bn=name_bn, defaults={'name_en': name_en, 'category': category, 'festival_kinds': kinds},
        )


def unseed(apps, schema_editor):
    Permission = apps.get_model('api', 'Permission')
    for module, action, *_ in NEW_PERMISSIONS:
        Permission.objects.filter(module=module, action=action).delete()
    apps.get_model('api', 'MarketKeyword').objects.filter(name_bn__in=[k[0] for k in KEYWORDS]).delete()


class Migration(migrations.Migration):

    dependencies = [
        ('api', '0184_market_demand'),
    ]

    operations = [
        migrations.RunPython(seed, unseed),
    ]
