$(function () {
    const purpose = $("#id_purpose");
    const other = $("#div_id_other_purpose");
    const toggle = () => {
        other.toggle(purpose.val() === "other");
        other.find("input").prop("required", purpose.val() === "other");
    };
    purpose.on("change", toggle);
    toggle();
});
