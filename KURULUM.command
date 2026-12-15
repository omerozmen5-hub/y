#!/bin/bash
# ytauto kurulumu (macOS): Finder'da bu dosyaya çift tıklayın; Terminal'de açılır.
# Asıl işi kurulum.sh yapar. Pencere kendiliğinden kapanmasın, mesajları okuyabilesiniz
# diye sonunda Enter beklenir.
cd "$(dirname "$0")" || exit 1
/bin/bash ./kurulum.sh "$@"
status=$?
echo
if [ "$status" -eq 0 ]; then
  echo "  Kurulum sihirbazı bitti."
else
  echo "  Kurulum tamamlanmadı (hata kodu $status). Yukarıdaki mesajı okuyun."
fi
read -r -p "  Pencereyi kapatmak için Enter'a basın... " _ || true
exit "$status"
